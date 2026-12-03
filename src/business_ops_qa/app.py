import argparse
import asyncio
import logging
import os
import signal
import sqlite3
from pathlib import Path
from threading import Thread

from .agent import ClaudeInvestigator
from .config import AccessPolicy, Settings
from .feishu import FeishuBot
from .privacy import Redactor
from .sources import OrderData, TraceLogs
from .state import ConversationStore
from .worker import Worker

LOG = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Feishu operations assistant")
    parser.add_argument("--config", type=Path, required=True, help="Path to the deployment TOML")
    parser.add_argument("--check-config", action="store_true", help="Validate config without connecting")
    parser.add_argument("--concurrency", type=int, choices=range(1, 9), default=2)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Keep the SQLite database, journals and temporary SDK directories private.
    os.umask(0o077)

    try:
        settings = Settings.load(args.config)
        policy = AccessPolicy(settings)
        _validate_source_tree(settings)
        if not settings.state_db.parent.is_dir():
            raise ValueError("Create the application database directory before startup")
        if args.check_config:
            print("Configuration valid")
            return
        secret = _required("FEISHU_APP_SECRET")
        dsn = _required("OPS_PROD_DB_DSN")
        sls_key = _required("ALIBABA_CLOUD_ACCESS_KEY_ID")
        sls_secret = _required("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
        sls_token = os.getenv("ALIBABA_CLOUD_SECURITY_TOKEN") or ""
        claude_key = _required("ANTHROPIC_API_KEY")
        redactor = Redactor([secret, dsn, sls_key, sls_secret, sls_token, claude_key])
        store = ConversationStore(settings.state_db)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"Invalid configuration: {error}\n")
    except sqlite3.Error:
        parser.exit(2, "Cannot initialize the application database\n")

    bot = FeishuBot(settings.app_id, secret, policy, store, redactor)
    orders = OrderData(dsn, settings.orders_view, settings.callbacks_view)
    investigator = ClaudeInvestigator(settings, orders, TraceLogs(sls_key, sls_secret, sls_token or None), redactor)
    worker = Worker(store, policy, investigator, bot)
    try:
        asyncio.run(_serve(bot, worker, args.concurrency))
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")


async def _serve(bot: FeishuBot, worker: Worker, concurrency: int) -> None:
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    listener_done = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopped.set)

    def listen() -> None:
        try:
            bot.listen()
        except Exception as error:
            LOG.error("Feishu listener stopped (%s)", type(error).__name__)
        finally:
            if not loop.is_closed():
                loop.call_soon_threadsafe(listener_done.set)

    Thread(target=listen, name="feishu-listener", daemon=True).start()
    listener_task = asyncio.create_task(listener_done.wait())
    tasks = [
        asyncio.create_task(stopped.wait()), listener_task,
        *(asyncio.create_task(worker.run()) for _ in range(concurrency)),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if listener_task in done and not stopped.is_set():
            raise RuntimeError("Feishu listener exited")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _required(name: str) -> str:
    if not (value := os.getenv(name)):
        raise ValueError(f"Set {name}")
    return value


def _validate_source_tree(settings: Settings) -> None:
    for name, source in settings.sources.items():
        for directory, subdirs, files in source.directory.walk():
            if any((directory / entry).is_symlink() for entry in [*subdirs, *files]):
                raise ValueError(f"Source snapshot {name} contains symlinks")
            if ".git" in subdirs or ".git" in files or ".claude" in subdirs:
                raise ValueError(f"Source snapshot {name} contains local Git or Claude configuration")
