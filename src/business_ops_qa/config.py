import hashlib
import json
import logging
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

LOG = logging.getLogger(__name__)
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:.@-]{0,127}", re.ASCII)
FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
COMMIT = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", re.ASCII)


@dataclass(frozen=True)
class Identity:
    tenant: str
    app: str
    user: str


@dataclass(frozen=True)
class Grant:
    services: frozenset[str]
    scopes: frozenset[str]

    @property
    def key(self) -> str:
        value = json.dumps([sorted(self.services), sorted(self.scopes)])
        return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class LogSource:
    endpoint: str
    project: str
    logstore: str
    trace_field: str
    scope_field: str


@dataclass(frozen=True)
class Source:
    directory: Path
    commit: str
    sls: LogSource | None


@dataclass(frozen=True)
class Settings:
    app_id: str
    state_db: Path
    access_file: Path
    codebase_root: Path
    sources: dict[str, Source]
    orders_view: tuple[str, str]
    callbacks_view: tuple[str, str]
    glossary: dict[str, str]

    @classmethod
    def load(cls, file: Path) -> "Settings":
        file = file.resolve()
        config = _toml(file)
        app_id = config["app_id"]
        if not IDENTIFIER.fullmatch(app_id):
            raise ValueError("Invalid Feishu app_id")
        root = Path(os.environ["CODEBASE_ROOT"]).resolve(strict=True)
        if not root.is_dir() or root == root.parent:
            raise ValueError("CODEBASE_ROOT must name a dedicated source directory")
        state_db = (file.parent / config["state_db"]).resolve()
        access = (file.parent / config["access_file"]).resolve()
        if any(path.is_relative_to(root) for path in (file, state_db, access)):
            raise ValueError("Keep config, access rules and application state outside CODEBASE_ROOT")
        sources = {}
        for name, entry in config["services"].items():
            if not IDENTIFIER.fullmatch(name):
                raise ValueError(f"Invalid service name: {name}")
            directory = (root / entry["directory"]).resolve(strict=True)
            if directory == root or not directory.is_relative_to(root) or not directory.is_dir():
                raise ValueError(f"Service {name} must have a subdirectory inside CODEBASE_ROOT")
            if any(
                directory.is_relative_to(source.directory)
                or source.directory.is_relative_to(directory)
                for source in sources.values()
            ):
                raise ValueError("Service directories must not overlap")
            commit = entry["commit"]
            if not COMMIT.fullmatch(commit):
                raise ValueError(f"Service {name} must declare a full commit hash")
            log = entry.get("sls")
            sls = LogSource(**log) if log is not None else None
            if sls and (not FIELD.fullmatch(sls.trace_field) or not FIELD.fullmatch(sls.scope_field)):
                raise ValueError(f"Invalid SLS index field for {name}")
            if sls and sls.trace_field == sls.scope_field:
                raise ValueError(f"SLS trace and scope indexes must differ for {name}")
            if sls:
                endpoint = urlsplit(sls.endpoint)
                if (
                    endpoint.scheme != "https" or not endpoint.hostname or endpoint.username
                    or endpoint.password or endpoint.path or endpoint.query or endpoint.fragment
                    or not all(IDENTIFIER.fullmatch(value) for value in (sls.project, sls.logstore))
                ):
                    raise ValueError(f"Invalid HTTPS SLS endpoint or resource for {name}")
            sources[name] = Source(directory, commit, sls)
        if not sources:
            raise ValueError("Configure at least one service")

        glossary = config.get("glossary", {})
        if len(glossary) > 30 or any(
            not isinstance(text, str) or len(term) > 60 or len(text) > 400
            for term, text in glossary.items()
        ):
            raise ValueError("Glossary must contain at most 30 short text entries")
        return cls(
            app_id=app_id,
            state_db=state_db,
            access_file=access,
            codebase_root=root,
            sources=sources,
            orders_view=_relation(config["postgres"]["orders_view"]),
            callbacks_view=_relation(config["postgres"]["callbacks_view"]),
            glossary=glossary,
        )


class AccessPolicy:
    """Look up the current grant for a verified Feishu identity."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._load()

    def get(self, actor: Identity) -> Grant | None:
        try:
            return self._load().get(actor)
        except (OSError, KeyError, TypeError, ValueError):
            LOG.warning("Access rules unavailable; refusing access")
            return None

    def _load(self) -> dict[Identity, Grant]:
        grants = {}
        for entry in _toml(self.settings.access_file)["users"]:
            actor = Identity(entry["tenant_key"], self.settings.app_id, entry["open_id"])
            if actor in grants or not all(IDENTIFIER.fullmatch(x) for x in (actor.tenant, actor.user)):
                raise ValueError("Invalid or duplicate Feishu user in access rules")
            services = entry["services"]
            scopes = entry["scopes"]
            if (
                not isinstance(services, list)
                or not isinstance(scopes, list)
                or not 1 <= len(scopes) <= 20
                or not services
                or not all(service in self.settings.sources for service in services)
                or not all(IDENTIFIER.fullmatch(scope) for scope in scopes)
            ):
                raise ValueError("Invalid service or business scope in access rules")
            grants[actor] = Grant(frozenset(services), frozenset(scopes))
        return grants


def _toml(file: Path) -> dict:
    with file.open("rb") as stream:
        return tomllib.load(stream)


def _relation(value: str) -> tuple[str, str]:
    schema, separator, name = value.partition(".")
    if not separator or not FIELD.fullmatch(schema) or not FIELD.fullmatch(name):
        raise ValueError("PostgreSQL views must use schema.view names")
    return schema, name
