import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg
from aliyun.log import GetLogsRequest, LogClient, LogException
from psycopg import sql
from psycopg.rows import dict_row

from .config import COMMIT, IDENTIFIER, LogSource

_LOG_LIMIT = 20
_QUERY_FIELDS = {
    "status", "updated_at", "attempted_at", "error_code", "trace_id",
    "event", "release_commit", "time",
}


@dataclass(frozen=True)
class QueryResult:
    status: str
    rows: list[dict]


class OrderData:
    """Read the status and latest callback of one order within the user's scopes."""

    def __init__(
        self, dsn: str, orders_view: tuple[str, str], callbacks_view: tuple[str, str],
    ):
        self.dsn = dsn
        self.orders_view = sql.Identifier(*orders_view)
        self.callbacks_view = sql.Identifier(*callbacks_view)

    async def order(self, order_id: str, scopes: frozenset[str]) -> QueryResult:
        return await self._lookup(
            sql.SQL("SELECT status, updated_at, trace_id FROM {}").format(self.orders_view),
            order_id, scopes,
        )

    async def callback(self, order_id: str, scopes: frozenset[str]) -> QueryResult:
        return await self._lookup(
            sql.SQL("SELECT status, attempted_at, error_code, trace_id FROM {}").format(
                self.callbacks_view
            ),
            order_id, scopes,
        )

    async def _lookup(self, select: sql.Composable, order_id: str, scopes: frozenset[str]) -> QueryResult:
        statement = select + sql.SQL(" WHERE order_id = %s AND scope_key = ANY(%s) LIMIT 2")
        try:
            async with await psycopg.AsyncConnection.connect(
                self.dsn, row_factory=dict_row, connect_timeout=4,
                options="-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=2000",
            ) as connection:
                cursor = await connection.execute(statement, (order_id, sorted(scopes)))
                rows = await cursor.fetchall()
        except psycopg.errors.QueryCanceled:
            return QueryResult("timeout", [])
        except psycopg.errors.InsufficientPrivilege:
            return QueryResult("forbidden", [])
        if len(rows) > 1:
            return QueryResult("ambiguous", [])
        return QueryResult("ok" if rows else "not_found", [_safe_row(row) for row in rows])


class TraceLogs:
    """Read an exact trace within authorized scopes and return structured log fields."""

    def __init__(self, key_id: str, secret: str, token: str | None):
        self.key_id = key_id
        self.secret = secret
        self.token = token

    async def search(
        self, source: LogSource, trace_id: str, scopes: frozenset[str], start: int, end: int,
    ) -> QueryResult:
        return await asyncio.to_thread(self._search, source, trace_id, scopes, start, end)

    def _search(
        self, source: LogSource, trace_id: str, scopes: frozenset[str], start: int, end: int,
    ) -> QueryResult:
        if not scopes or not all(IDENTIFIER.fullmatch(value) for value in (trace_id, *scopes)):
            return QueryResult("invalid_input", [])
        scope_filter = " or ".join(f'{source.scope_field}:"{scope}"' for scope in sorted(scopes))
        query = f'{source.trace_field}:"{trace_id}" and ({scope_filter})'
        client = LogClient(source.endpoint, self.key_id, self.secret, self.token)
        client.timeout = 4
        request = GetLogsRequest(
            source.project, source.logstore, start, end, query=query, line=_LOG_LIMIT + 1,
        )
        try:
            response = client.get_logs(request)
        except LogException as error:
            if error.get_error_code() in {"Unauthorized", "Forbidden", "AccessDenied"}:
                return QueryResult("forbidden", [])
            if error.get_error_code() in {"RequestTimeout", "RequestTimeOut"}:
                return QueryResult("timeout", [])
            raise
        logs = response.get_logs()
        rows = []
        for log in logs[:_LOG_LIMIT]:
            values = log.contents
            # Index matching can be broader than literal equality; never forward those rows.
            if values.get(source.trace_field) != trace_id or values.get(source.scope_field) not in scopes:
                continue
            event = {key: values.get(key) for key in ("event", "status", "error_code", "release_commit")}
            event["time"] = datetime.fromtimestamp(log.get_time(), UTC)
            rows.append(_safe_row(event))
        if not response.is_completed() or len(logs) > _LOG_LIMIT or len(rows) != len(logs):
            return QueryResult("incomplete", rows)
        return QueryResult("ok" if rows else "not_found", rows)


def _safe_row(row: dict) -> dict:
    safe = {}
    for key, value in row.items():
        if key not in _QUERY_FIELDS:
            continue
        if isinstance(value, datetime) and value.utcoffset() is not None:
            safe[key] = value.astimezone(UTC).isoformat(timespec="seconds")
        elif isinstance(value, str) and IDENTIFIER.fullmatch(value):
            if key != "release_commit" or COMMIT.fullmatch(value):
                safe[key] = value
    return safe
