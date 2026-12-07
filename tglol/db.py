from __future__ import annotations

from dataclasses import dataclass, fields
import sqlite3
from typing import Any

from tglol.config import Config
from tglol.registration import services_to_storage


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT,
    telegram_user_id INTEGER,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    session_path TEXT NOT NULL,
    json_original_path TEXT,
    json_effective_path TEXT,
    json_source TEXT NOT NULL,
    twofa_password TEXT,
    source_type TEXT NOT NULL,
    account_stage TEXT NOT NULL DEFAULT 'nereg',
    registration_service TEXT,
    registration_services TEXT,
    status TEXT NOT NULL,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workers (
    user_id INTEGER PRIMARY KEY,
    first_name TEXT NOT NULL,
    last_name TEXT,
    username TEXT,
    remaining_limit INTEGER NOT NULL DEFAULT 0,
    configured_limit INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS worker_activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    worker_id INTEGER NOT NULL,
    requested_count INTEGER NOT NULL,
    delivered_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS worker_activity_user ON worker_activity(worker_id);
CREATE TABLE IF NOT EXISTS stats_users (
    user_id INTEGER PRIMARY KEY,
    first_name TEXT NOT NULL,
    last_name TEXT,
    username TEXT
);
CREATE TABLE IF NOT EXISTS worker_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id INTEGER NOT NULL,
    worker_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    phone TEXT,
    delivered_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(activity_id, account_id)
);
CREATE INDEX IF NOT EXISTS worker_deliveries_worker ON worker_deliveries(worker_id);
CREATE TABLE IF NOT EXISTS issue_activity (
    account_id INTEGER PRIMARY KEY,
    delivered_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS failure_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL UNIQUE,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    prompt_id INTEGER NOT NULL,
    phone TEXT,
    file_id TEXT,
    media_type TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS failure_recipients (
    account_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (account_id, user_id)
);

"""


@dataclass(frozen=True)
class Account:
    id: int
    phone: str | None
    telegram_user_id: int | None
    username: str | None
    first_name: str | None
    last_name: str | None
    session_path: str
    json_original_path: str | None
    json_effective_path: str | None
    json_source: str
    twofa_password: str | None
    source_type: str
    account_stage: str
    registration_service: str | None
    registration_services: str | None
    status: str
    created_by: int | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Worker:
    user_id: int
    first_name: str
    last_name: str | None
    username: str | None
    remaining_limit: int
    configured_limit: int
    created_by: int | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class WorkerStats:
    worker: Worker
    trigger_count: int
    requested_count: int
    issued_count: int
    phones: tuple[str, ...]


@dataclass(frozen=True)
class WorkerDelivery:
    worker_id: int
    first_name: str
    last_name: str | None
    username: str | None
    account_id: int
    phone: str | None
    delivered_at: str


@dataclass(frozen=True)
class WorkerResetResult:
    worker: Worker
    previous_remaining: int
    restored_count: int
    trigger_count: int
    requested_count: int
    issued_count: int


def connect(config: Config) -> sqlite3.Connection:
    connection = sqlite3.connect(config.db_path)
    connection.row_factory = sqlite3.Row
    return connection


def _phone_key(phone: str | None) -> str | None:
    digits = "".join(char for char in str(phone or "") if char.isdigit())
    return digits or None


def _connect_issue_lock_db(config: Config) -> sqlite3.Connection | None:
    path = config.issuance_lock_db_path
    if path is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS phone_issue_locks (
            phone_key TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK(state IN ('processing', 'issued')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    return connection


def _reserve_phone_keys(config: Config, phones: list[str | None]) -> set[str]:
    """Reserve phone numbers across every bot configured with the same lock DB."""
    keys = list(dict.fromkeys(key for phone in phones if (key := _phone_key(phone))))
    if not keys:
        return set()
    connection = _connect_issue_lock_db(config)
    if connection is None:
        return set(keys)
    try:
        connection.execute("BEGIN IMMEDIATE")
        reserved: set[str] = set()
        for key in keys:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO phone_issue_locks (phone_key, state) VALUES (?, 'processing')",
                (key,),
            )
            if cursor.rowcount:
                reserved.add(key)
        connection.commit()
        return reserved
    finally:
        connection.close()


def _release_phone_keys(config: Config, phones: list[str | None]) -> None:
    keys = list(dict.fromkeys(key for phone in phones if (key := _phone_key(phone))))
    if not keys:
        return
    connection = _connect_issue_lock_db(config)
    if connection is None:
        return
    try:
        placeholders = ",".join("?" for _ in keys)
        connection.execute(
            f"DELETE FROM phone_issue_locks WHERE state = 'processing' AND phone_key IN ({placeholders})",
            keys,
        )
        connection.commit()
    finally:
        connection.close()


def _mark_phone_keys_issued(config: Config, phones: list[str | None]) -> None:
    keys = list(dict.fromkeys(key for phone in phones if (key := _phone_key(phone))))
    if not keys:
        return
    connection = _connect_issue_lock_db(config)
    if connection is None:
        return
    try:
        connection.executemany(
            "INSERT OR IGNORE INTO phone_issue_locks (phone_key, state) VALUES (?, 'issued')",
            [(key,) for key in keys],
        )
        connection.executemany(
            "UPDATE phone_issue_locks SET state = 'issued', updated_at = datetime('now') WHERE phone_key = ?",
            [(key,) for key in keys],
        )
        connection.commit()
    finally:
        connection.close()


def init_db(config: Config) -> None:
    processing_phones: list[str | None] = []
    issued_phones: list[str | None] = []
    with connect(config) as connection:
        _migrate_legacy_workers_table(connection)
        connection.executescript(SCHEMA)
        _ensure_column(connection, "accounts", "account_stage", "TEXT NOT NULL DEFAULT 'nereg'")
        _ensure_column(connection, "accounts", "registration_service", "TEXT")
        _ensure_column(connection, "accounts", "registration_services", "TEXT")
        connection.execute(
            """
            UPDATE accounts
            SET registration_services = registration_service
            WHERE registration_services IS NULL
              AND registration_service IS NOT NULL
              AND registration_service != ''
            """
        )
        # A restart cancels in-memory code watchers, so their reservations must not persist.
        processing_phones = [
            row["phone"] for row in connection.execute(
                "SELECT phone FROM accounts WHERE account_stage = 'processing'"
            ).fetchall()
        ]
        issued_phones = [
            row["phone"] for row in connection.execute(
                "SELECT phone FROM accounts WHERE account_stage IN ('issued', 'failed')"
            ).fetchall()
        ]
        connection.execute(
            """
            UPDATE accounts
            SET account_stage = 'nereg',
                registration_service = NULL,
                registration_services = NULL
            WHERE account_stage = 'processing'
            """
        )
    _release_phone_keys(config, processing_phones)
    # The shared lock DB may have been created after existing accounts were
    # already issued. Seed those historical reservations so a duplicate copy
    # in the other bot's separate database cannot be handed out as clean.
    _mark_phone_keys_issued(config, issued_phones)



def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _unique_legacy_table_name(connection: sqlite3.Connection, base: str) -> str:
    if not _table_exists(connection, base):
        return base
    index = 1
    while _table_exists(connection, f"{base}_{index}"):
        index += 1
    return f"{base}_{index}"


def _migrate_legacy_workers_table(connection: sqlite3.Connection) -> None:
    columns = _table_columns(connection, "workers")
    if not columns or "user_id" in columns:
        return

    legacy_table = _unique_legacy_table_name(connection, "workers_legacy")
    connection.execute(f"ALTER TABLE workers RENAME TO {legacy_table}")
    connection.executescript(SCHEMA)

    legacy_columns = _table_columns(connection, legacy_table)
    if "telegram_id" not in legacy_columns:
        return

    name_expr = "coalesce(nullif(name, ''), 'Unknown')" if "name" in legacy_columns else "'Unknown'"
    limit_expr = "configured_limit" if "configured_limit" in legacy_columns else "0"
    created_expr = "created_at" if "created_at" in legacy_columns else "datetime('now')"
    connection.execute(
        f"""
        INSERT OR IGNORE INTO workers (
            user_id, first_name, last_name, username,
            remaining_limit, configured_limit, created_by, created_at, updated_at
        )
        SELECT telegram_id, {name_expr}, NULL, NULL,
               coalesce({limit_expr}, 0), coalesce({limit_expr}, 0),
               NULL, coalesce({created_expr}, datetime('now')), datetime('now')
        FROM {legacy_table}
        WHERE telegram_id IS NOT NULL
        """
    )

def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}


def _ensure_column(connection: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    if column not in _table_columns(connection, table):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _account_from_row(row: sqlite3.Row) -> Account:
    values = dict(row)
    names = {field.name for field in fields(Account)}
    return Account(**{name: values.get(name) for name in names})


def _worker_from_row(row: sqlite3.Row) -> Worker:
    values = dict(row)
    return Worker(**{field.name: values.get(field.name) for field in fields(Worker)})


def get_worker(config: Config, user_id: int) -> Worker | None:
    with connect(config) as connection:
        row = connection.execute("SELECT * FROM workers WHERE user_id = ?", (user_id,)).fetchone()
    return _worker_from_row(row) if row else None


def list_workers(config: Config) -> list[Worker]:
    with connect(config) as connection:
        rows = connection.execute(
            "SELECT * FROM workers ORDER BY first_name COLLATE NOCASE, last_name COLLATE NOCASE, user_id"
        ).fetchall()
    return [_worker_from_row(row) for row in rows]


def save_worker(
    config: Config,
    *,
    user_id: int,
    first_name: str,
    last_name: str | None,
    username: str | None,
    remaining_limit: int,
    created_by: int | None,
) -> None:
    if remaining_limit < 0:
        raise ValueError("worker limit cannot be negative")
    with connect(config) as connection:
        connection.execute(
            """
            INSERT INTO workers (
                user_id, first_name, last_name, username,
                remaining_limit, configured_limit, created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                first_name = excluded.first_name,
                last_name = excluded.last_name,
                username = excluded.username,
                remaining_limit = excluded.remaining_limit,
                configured_limit = excluded.configured_limit,
                updated_at = datetime('now')
            """,
            (user_id, first_name, last_name, username, remaining_limit, remaining_limit, created_by),
        )


def set_worker_limit(config: Config, user_id: int, remaining_limit: int) -> bool:
    if remaining_limit < 0:
        raise ValueError("worker limit cannot be negative")
    with connect(config) as connection:
        cursor = connection.execute(
            """
            UPDATE workers
            SET remaining_limit = ?, configured_limit = ?, updated_at = datetime('now')
            WHERE user_id = ?
            """,
            (remaining_limit, remaining_limit, user_id),
        )
        return bool(cursor.rowcount)


def update_worker_identity(
    config: Config,
    user_id: int,
    *,
    first_name: str,
    last_name: str | None,
    username: str | None,
) -> bool:
    with connect(config) as connection:
        cursor = connection.execute(
            """
            UPDATE workers
            SET first_name = ?, last_name = ?, username = ?, updated_at = datetime('now')
            WHERE user_id = ?
            """,
            (first_name, last_name, username, user_id),
        )
        return bool(cursor.rowcount)


def delete_worker(config: Config, user_id: int) -> bool:
    with connect(config) as connection:
        connection.execute("DELETE FROM worker_issues WHERE worker_id = ?", (user_id,))
        connection.execute("DELETE FROM worker_requests WHERE worker_id = ?", (user_id,))
        cursor = connection.execute("DELETE FROM workers WHERE user_id = ?", (user_id,))
        return bool(cursor.rowcount)


def claim_accounts_for_worker(
    config: Config,
    account_ids: list[int],
    *,
    worker_id: int | None,
    requested_count: int | None = None,
    reserve_stage: str = "issued",
) -> list[Account]:
    """Atomically log a request, reserve accounts and consume the worker's quota."""
    if requested_count is not None and requested_count < 0:
        raise ValueError("requested count cannot be negative")
    if reserve_stage not in {"processing", "issued"}:
        raise ValueError("unknown reserve stage")
    if not account_ids and worker_id is None:
        return []
    unique_ids = list(dict.fromkeys(account_ids))
    requested_count = len(unique_ids) if requested_count is None else requested_count
    with connect(config) as connection:
        connection.execute("BEGIN IMMEDIATE")
        allowed = len(unique_ids)
        if worker_id is not None:
            worker_row = connection.execute(
                "SELECT remaining_limit FROM workers WHERE user_id = ?",
                (worker_id,),
            ).fetchone()
            if not worker_row:
                return []
            allowed = min(allowed, int(worker_row["remaining_limit"]))

        rows: list[sqlite3.Row] = []
        if unique_ids and allowed > 0:
            placeholders = ",".join("?" for _ in unique_ids)
            rows = connection.execute(
                f"SELECT * FROM accounts WHERE id IN ({placeholders}) "
                "AND account_stage NOT IN ('issued', 'processing', 'failed') AND status = 'active'",
                unique_ids,
            ).fetchall()
        busy_phone_keys = {
            key
            for row in connection.execute(
                "SELECT phone FROM accounts WHERE account_stage IN ('issued', 'processing', 'failed')"
            ).fetchall()
            if (key := _phone_key(row["phone"]))
        }
        by_id = {int(row["id"]): row for row in rows}
        # A phone can be imported more than once under different account IDs.
        # Reserve at most one row for a phone in a request, then let the stage
        # guard above block every duplicate row while that phone is in use.
        claimed_ids: list[int] = []
        claimed_phones: set[str] = set()
        for account_id in unique_ids:
            row = by_id.get(account_id)
            if not row:
                continue
            phone = str(row["phone"] or "")
            phone_key = _phone_key(phone)
            if phone_key and (phone_key in busy_phone_keys or phone_key in claimed_phones):
                continue
            claimed_ids.append(account_id)
            if phone_key:
                claimed_phones.add(phone_key)
            if len(claimed_ids) >= allowed:
                break

        reserved_keys = _reserve_phone_keys(
            config, [by_id[account_id]["phone"] for account_id in claimed_ids]
        )
        claimed_ids = [
            account_id for account_id in claimed_ids
            if not _phone_key(by_id[account_id]["phone"])
            or _phone_key(by_id[account_id]["phone"]) in reserved_keys
        ]

        request_id: int | None = None
        if worker_id is not None:
            cursor = connection.execute(
                """
                INSERT INTO worker_requests (worker_id, requested_count, issued_count)
                VALUES (?, ?, ?)
                """,
                (worker_id, requested_count, len(claimed_ids)),
            )
            request_id = int(cursor.lastrowid)

        if not claimed_ids:
            return []

        claimed_placeholders = ",".join("?" for _ in claimed_ids)
        connection.execute(
            f"""
            UPDATE accounts
            SET account_stage = ?, registration_service = NULL,
                registration_services = NULL, updated_at = datetime('now')
            WHERE id IN ({claimed_placeholders}) AND account_stage NOT IN ('issued', 'processing', 'failed') AND status = 'active'
            """,
            [reserve_stage, *claimed_ids],
        )
        if worker_id is not None:
            connection.execute(
                """
                UPDATE workers
                SET remaining_limit = remaining_limit - ?, updated_at = datetime('now')
                WHERE user_id = ?
                """,
                (len(claimed_ids), worker_id),
            )
            connection.executemany(
                """
                INSERT INTO worker_issues (request_id, worker_id, account_id, phone)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (request_id, worker_id, account_id, by_id[account_id]["phone"])
                    for account_id in claimed_ids
                ],
            )
        return [_account_from_row(by_id[account_id]) for account_id in claimed_ids]


def _worker_stats_from_connection(connection: sqlite3.Connection) -> list[WorkerStats]:
    worker_rows = connection.execute(
        "SELECT * FROM workers ORDER BY first_name COLLATE NOCASE, last_name COLLATE NOCASE, user_id"
    ).fetchall()
    request_rows = connection.execute(
        """
        SELECT worker_id,
               count(*) AS trigger_count,
               coalesce(sum(requested_count), 0) AS requested_count,
               coalesce(sum(issued_count), 0) AS issued_count
        FROM worker_requests
        GROUP BY worker_id
        """
    ).fetchall()
    totals = {
        int(row["worker_id"]): (
            int(row["trigger_count"]), int(row["requested_count"]), int(row["issued_count"])
        )
        for row in request_rows
    }
    issue_rows = connection.execute(
        "SELECT worker_id, phone FROM worker_issues ORDER BY id"
    ).fetchall()
    phones: dict[int, list[str]] = {}
    for row in issue_rows:
        phones.setdefault(int(row["worker_id"]), []).append(str(row["phone"] or "-"))

    result: list[WorkerStats] = []
    for row in worker_rows:
        worker = _worker_from_row(row)
        trigger_count, requested_count, issued_count = totals.get(worker.user_id, (0, 0, 0))
        result.append(
            WorkerStats(
                worker=worker,
                trigger_count=trigger_count,
                requested_count=requested_count,
                issued_count=issued_count,
                phones=tuple(phones.get(worker.user_id, [])),
            )
        )
    return result


def list_worker_stats(config: Config) -> list[WorkerStats]:
    with connect(config) as connection:
        return _worker_stats_from_connection(connection)


def reset_worker_limit(config: Config, user_id: int) -> WorkerResetResult | None:
    """Reset one worker's quota and statistics without affecting other workers."""
    with connect(config) as connection:
        connection.execute("BEGIN IMMEDIATE")
        item = next(
            (stats for stats in _worker_stats_from_connection(connection) if stats.worker.user_id == user_id),
            None,
        )
        if item is None:
            return None
        result = WorkerResetResult(
            worker=item.worker,
            previous_remaining=item.worker.remaining_limit,
            restored_count=max(0, item.worker.configured_limit - item.worker.remaining_limit),
            trigger_count=item.trigger_count,
            requested_count=item.requested_count,
            issued_count=item.issued_count,
        )
        connection.execute(
            """
            UPDATE workers
            SET remaining_limit = configured_limit, updated_at = datetime('now')
            WHERE user_id = ?
            """,
            (user_id,),
        )
        connection.execute("DELETE FROM worker_issues WHERE worker_id = ?", (user_id,))
        connection.execute("DELETE FROM worker_requests WHERE worker_id = ?", (user_id,))
        return result


def reset_worker_limits(config: Config) -> list[WorkerResetResult]:
    """Restore configured limits and start a fresh statistics period."""
    with connect(config) as connection:
        connection.execute("BEGIN IMMEDIATE")
        stats = _worker_stats_from_connection(connection)
        results = [
            WorkerResetResult(
                worker=item.worker,
                previous_remaining=item.worker.remaining_limit,
                restored_count=max(0, item.worker.configured_limit - item.worker.remaining_limit),
                trigger_count=item.trigger_count,
                requested_count=item.requested_count,
                issued_count=item.issued_count,
            )
            for item in stats
        ]
        connection.execute(
            """
            UPDATE workers
            SET remaining_limit = configured_limit, updated_at = datetime('now')
            """
        )
        connection.execute("DELETE FROM worker_issues")
        connection.execute("DELETE FROM worker_requests")
        return results


def add_account(config: Config, values: dict[str, Any]) -> int:
    columns = ", ".join(values.keys())
    placeholders = ", ".join(f":{key}" for key in values)
    with connect(config) as connection:
        cursor = connection.execute(
            f"INSERT INTO accounts ({columns}) VALUES ({placeholders})",
            values,
        )
        return int(cursor.lastrowid)


def list_accounts(
    config: Config,
    limit: int = 20,
    offset: int = 0,
    account_stage: str | None = None,
    excluded_account_stage: str | None = None,
    registration_service: str | None = None,
    excluded_registration_service: str | None = None,
) -> list[Account]:
    clauses: list[str] = []
    params: list[Any] = []
    if account_stage is not None:
        clauses.append("account_stage = ?")
        params.append(account_stage)
    if excluded_account_stage is not None:
        if isinstance(excluded_account_stage, (list, tuple, set, frozenset)):
            stages = list(excluded_account_stage)
            placeholders = ",".join("?" for _ in stages)
            clauses.append(f"account_stage NOT IN ({placeholders})")
            params.extend(stages)
        else:
            clauses.append("account_stage != ?")
            params.append(excluded_account_stage)
    if registration_service is not None:
        clauses.append("instr(',' || coalesce(nullif(registration_services, ''), registration_service, '') || ',', ?) > 0")
        params.append(f",{registration_service},")
    if excluded_registration_service is not None:
        clauses.append("instr(',' || coalesce(nullif(registration_services, ''), registration_service, '') || ',', ?) = 0")
        params.append(f",{excluded_registration_service},")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with connect(config) as connection:
        rows = connection.execute(
            f"SELECT * FROM accounts {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return [_account_from_row(row) for row in rows]


def list_accounts_by_scope(
    config: Config,
    *,
    account_stage: str | None = None,
    excluded_account_stage: str | None = None,
    registration_service: str | None = None,
    excluded_registration_service: str | None = None,
) -> list[Account]:
    return list_accounts(
        config,
        limit=100000,
        offset=0,
        account_stage=account_stage,
        excluded_account_stage=excluded_account_stage,
        registration_service=registration_service,
        excluded_registration_service=excluded_registration_service,
    )


def get_account(config: Config, account_id: int) -> Account | None:
    with connect(config) as connection:
        row = connection.execute(
            "SELECT * FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
    return _account_from_row(row) if row else None


def count_accounts(config: Config) -> int:
    return count_accounts_by_stage(config)


def count_accounts_by_stage(
    config: Config,
    account_stage: str | None = None,
    excluded_account_stage: str | None = None,
    registration_service: str | None = None,
    excluded_registration_service: str | None = None,
) -> int:
    clauses: list[str] = []
    params: list[Any] = []
    if account_stage is not None:
        clauses.append("account_stage = ?")
        params.append(account_stage)
    if excluded_account_stage is not None:
        if isinstance(excluded_account_stage, (list, tuple, set, frozenset)):
            stages = list(excluded_account_stage)
            placeholders = ",".join("?" for _ in stages)
            clauses.append(f"account_stage NOT IN ({placeholders})")
            params.extend(stages)
        else:
            clauses.append("account_stage != ?")
            params.append(excluded_account_stage)
    if registration_service is not None:
        clauses.append("instr(',' || coalesce(nullif(registration_services, ''), registration_service, '') || ',', ?) > 0")
        params.append(f",{registration_service},")
    if excluded_registration_service is not None:
        clauses.append("instr(',' || coalesce(nullif(registration_services, ''), registration_service, '') || ',', ?) = 0")
        params.append(f",{excluded_registration_service},")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with connect(config) as connection:
        return int(connection.execute(f"SELECT COUNT(*) FROM accounts {where}", params).fetchone()[0])


def set_account_stage(
    config: Config,
    account_id: int,
    account_stage: str,
    registration_service: str | None = None,
    registration_services=None,
) -> None:
    if account_stage not in {"nereg", "reg", "processing", "issued", "failed"}:
        raise ValueError("unknown account stage")
    if account_stage == "reg":
        if registration_services is None and registration_service is not None:
            registration_services = (registration_service,)
        stored_services = services_to_storage(registration_services)
        if not stored_services:
            raise ValueError("unknown registration service")
        first_service = stored_services.split(",", 1)[0]
    else:
        stored_services = None
        first_service = None
    phone: str | None = None
    with connect(config) as connection:
        row = connection.execute("SELECT phone FROM accounts WHERE id = ?", (account_id,)).fetchone()
        phone = row["phone"] if row else None
        connection.execute(
            """
            UPDATE accounts
            SET account_stage = ?,
                registration_service = ?,
                registration_services = ?,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (account_stage, first_service, stored_services, account_id),
        )
    if account_stage == "issued":
        _mark_phone_keys_issued(config, [phone])
    elif account_stage == "nereg":
        _release_phone_keys(config, [phone])


def update_account_status(config: Config, account_id: int, status: str) -> None:
    with connect(config) as connection:
        connection.execute(
            "UPDATE accounts SET status = ?, updated_at = datetime('now') WHERE id = ?",
            (status, account_id),
        )


def delete_account_row(config: Config, account_id: int) -> None:
    phone: str | None = None
    stage: str | None = None
    with connect(config) as connection:
        row = connection.execute(
            "SELECT phone, account_stage FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if row:
            phone, stage = row["phone"], row["account_stage"]
        connection.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    if stage == "processing":
        _release_phone_keys(config, [phone])


def delete_accounts_by_stage(
    config: Config,
    *,
    account_stage: str | None = None,
    excluded_account_stage: str | None = None,
    registration_service: str | None = None,
    excluded_registration_service: str | None = None,
) -> int:
    clauses: list[str] = []
    params: list[Any] = []
    if account_stage is not None:
        if account_stage not in {"nereg", "reg", "processing", "issued", "failed"}:
            raise ValueError("unknown account stage")
        clauses.append("account_stage = ?")
        params.append(account_stage)
    if excluded_account_stage is not None:
        if isinstance(excluded_account_stage, (list, tuple, set, frozenset)):
            stages = list(excluded_account_stage)
            placeholders = ",".join("?" for _ in stages)
            clauses.append(f"account_stage NOT IN ({placeholders})")
            params.extend(stages)
        else:
            clauses.append("account_stage != ?")
            params.append(excluded_account_stage)
    if registration_service is not None:
        clauses.append("instr(',' || coalesce(nullif(registration_services, ''), registration_service, '') || ',', ?) > 0")
        params.append(f",{registration_service},")
    if excluded_registration_service is not None:
        clauses.append("instr(',' || coalesce(nullif(registration_services, ''), registration_service, '') || ',', ?) = 0")
        params.append(f",{excluded_registration_service},")
    with connect(config) as connection:
        cursor = connection.execute(
            f"DELETE FROM accounts WHERE {' AND '.join(clauses)}",
            params,
        )
        return int(cursor.rowcount or 0)


def record_issue_delivery(config: Config, account_id: int) -> None:
    with connect(config) as connection:
        connection.execute("INSERT OR IGNORE INTO issue_activity (account_id) VALUES (?)", (account_id,))


def issued_activity_count(config: Config) -> int:
    with connect(config) as connection:
        row = connection.execute("SELECT COUNT(*) AS total FROM issue_activity").fetchone()
    return int(row["total"])


def can_report_failure(config: Config, account_id: int, user_id: int) -> bool:
    with connect(config) as connection:
        return connection.execute(
            "SELECT 1 FROM accounts a WHERE a.id = ? AND a.account_stage IN ('issued', 'processing') "
            "AND (EXISTS (SELECT 1 FROM worker_deliveries d WHERE d.account_id = a.id AND d.worker_id = ?) "
            "OR EXISTS (SELECT 1 FROM failure_recipients r WHERE r.account_id = a.id AND r.user_id = ?))",
            (account_id, user_id, user_id),
        ).fetchone() is not None


def record_failure_recipient(config: Config, account_id: int, user_id: int) -> None:
    """Keep proof eligibility independent of statistics resets."""
    with connect(config) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO failure_recipients (account_id, user_id) VALUES (?, ?)",
            (account_id, user_id),
        )


def begin_failure_report(config: Config, account_id: int, user_id: int, chat_id: int, prompt_id: int) -> None:
    with connect(config) as connection:
        connection.execute(
            "INSERT INTO failure_reports (account_id, user_id, chat_id, prompt_id, phone) "
            "SELECT id, ?, ?, ?, phone FROM accounts WHERE id = ? "
            "ON CONFLICT(account_id) DO UPDATE SET user_id=excluded.user_id, "
            "chat_id=excluded.chat_id, prompt_id=excluded.prompt_id WHERE failure_reports.file_id IS NULL",
            (user_id, chat_id, prompt_id, account_id),
        )


def pending_failure_report(config: Config, user_id: int, chat_id: int, reply_id: int | None = None):
    with connect(config) as connection:
        rows = connection.execute(
            "SELECT * FROM failure_reports WHERE user_id = ? AND chat_id = ? AND file_id IS NULL "
            + ("AND prompt_id = ?" if reply_id is not None else ""),
            (user_id, chat_id, reply_id) if reply_id is not None else (user_id, chat_id),
        ).fetchall()
    return dict(rows[0]) if len(rows) == 1 else None


def get_failure_report(config: Config, account_id: int):
    with connect(config) as connection:
        row = connection.execute(
            "SELECT * FROM failure_reports WHERE account_id = ? AND file_id IS NOT NULL", (account_id,)
        ).fetchone()
    return dict(row) if row else None


def cancel_failure_report(config: Config, report_id: int) -> None:
    with connect(config) as connection:
        connection.execute("DELETE FROM failure_reports WHERE id = ? AND file_id IS NULL", (report_id,))


def finish_failure_report(config: Config, report_id: int, file_id: str, media_type: str) -> bool:
    with connect(config) as connection:
        connection.execute("BEGIN IMMEDIATE")
        report = connection.execute(
            "SELECT * FROM failure_reports WHERE id = ? AND file_id IS NULL", (report_id,)
        ).fetchone()
        if not report:
            return False
        updated = connection.execute(
            "UPDATE accounts SET account_stage = 'failed', updated_at = datetime('now') "
            "WHERE id = ? AND account_stage IN ('issued', 'processing')", (report["account_id"],)
        )
        if not updated.rowcount:
            return False
        connection.execute(
            "UPDATE failure_reports SET file_id = ?, media_type = ? WHERE id = ?",
            (file_id, media_type, report_id),
        )
        return True


def record_worker_request(
    config: Config, user_id: int, requested_count: int, *,
    first_name: str | None = None, last_name: str | None = None, username: str | None = None,
) -> int:
    """Record one accepted trigger, including requests when the stock is empty."""
    with connect(config) as connection:
        if first_name is not None:
            connection.execute(
                "INSERT INTO stats_users (user_id, first_name, last_name, username) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name, "
                "last_name=excluded.last_name, username=excluded.username",
                (user_id, first_name, last_name, username),
            )
        cursor = connection.execute(
            "INSERT INTO worker_activity (worker_id, requested_count) VALUES (?, ?)",
            (user_id, requested_count),
        )
        return int(cursor.lastrowid)


def record_worker_delivery(config: Config, request_id: int, account: Account | None = None) -> None:
    """Record a delivered code; account details are stored only after a real delivery."""
    with connect(config) as connection:
        if account is None:
            connection.execute(
                "UPDATE worker_activity SET delivered_count = delivered_count + 1 WHERE id = ?",
                (request_id,),
            )
            return
        activity = connection.execute(
            "SELECT worker_id FROM worker_activity WHERE id = ?", (request_id,)
        ).fetchone()
        if not activity:
            return
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO worker_deliveries (
                activity_id, worker_id, account_id, phone
            ) VALUES (?, ?, ?, ?)
            """,
            (request_id, int(activity["worker_id"]), account.id, account.phone),
        )
        if cursor.rowcount:
            connection.execute(
                "UPDATE worker_activity SET delivered_count = delivered_count + 1 WHERE id = ?",
                (request_id,),
            )


def list_worker_deliveries(
    config: Config, user_id: int | None = None, *, successful_only: bool = False,
) -> list[WorkerDelivery]:
    filters = ["d.worker_id = ?"] if user_id is not None else []
    if successful_only:
        # This report describes successful issued accounts, not the raw audit
        # log. Joining current storage also prevents deleted failures reappearing.
        filters.extend([
            "a.account_stage = 'issued'",
            "NOT EXISTS (SELECT 1 FROM failure_reports f WHERE f.account_id = d.account_id AND f.file_id IS NOT NULL)",
        ])
    clauses = "WHERE " + " AND ".join(filters) if filters else ""
    params: tuple[int, ...] = (user_id,) if user_id is not None else ()
    with connect(config) as connection:
        rows = connection.execute(
            f"""
            SELECT d.worker_id, COALESCE(s.first_name, w.first_name, 'Без имени') AS first_name,
                   CASE WHEN s.user_id IS NOT NULL THEN s.last_name ELSE w.last_name END AS last_name,
                   CASE WHEN s.user_id IS NOT NULL THEN s.username ELSE w.username END AS username,
                   d.account_id, d.phone, d.delivered_at
            FROM worker_deliveries d
            LEFT JOIN workers w ON w.user_id = d.worker_id
            LEFT JOIN stats_users s ON s.user_id = d.worker_id
            LEFT JOIN accounts a ON a.id = d.account_id
            {clauses}
            ORDER BY d.id
            """,
            params,
        ).fetchall()
    return [WorkerDelivery(**dict(row)) for row in rows]


def worker_activity_stats(config: Config) -> dict[int, dict[str, int]]:
    with connect(config) as connection:
        rows = connection.execute(
            "SELECT worker_id, COUNT(*) AS requests, SUM(requested_count) AS requested, "
            "SUM(delivered_count) AS delivered FROM worker_activity GROUP BY worker_id"
        ).fetchall()
    return {row['worker_id']: dict(row) for row in rows}


def clear_worker_activity(config: Config, user_id: int | None = None) -> None:
    with connect(config) as connection:
        if user_id is None:
            connection.execute("DELETE FROM issue_activity")
            connection.execute("DELETE FROM worker_deliveries")
            connection.execute("DELETE FROM worker_activity")
        else:
            connection.execute("DELETE FROM worker_deliveries WHERE worker_id = ?", (user_id,))
            connection.execute("DELETE FROM worker_activity WHERE worker_id = ?", (user_id,))


def revoke_worker_access(config: Config, user_id: int) -> None:
    with connect(config) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO stats_users (user_id, first_name, last_name, username) "
            "SELECT user_id, first_name, last_name, username FROM workers WHERE user_id = ?",
            (user_id,),
        )
        connection.execute("DELETE FROM workers WHERE user_id = ?", (user_id,))
