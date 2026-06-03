from contextlib import contextmanager
from pathlib import Path
import time
from urllib.parse import unquote, urlsplit

from sqlalchemy import event, inspect, text
from sqlalchemy.exc import OperationalError, PendingRollbackError
from sqlalchemy.pool import NullPool
from sqlmodel import Session, SQLModel, create_engine

from .config import get_settings


settings = get_settings()
CRITICAL_TABLES = frozenset(
    {
        "lead",
        "threadstate",
        "conversationmessage",
        "scheduledmessage",
        "systemstate",
        "inboundreplyjob",
    }
)


def validate_database_url(database_url: str) -> None:
    normalized = (database_url or "").strip()
    if not normalized:
        raise RuntimeError("DATABASE_URL is empty.")
    if (
        normalized.startswith("sqlite:///")
        and not normalized.startswith("sqlite:////")
        and normalized != "sqlite:///:memory:"
    ):
        raise RuntimeError(
            "DATABASE_URL must use an absolute sqlite path like sqlite:////data/whatsapp_setter_engine.db."
        )


def sqlite_database_path(database_url: str) -> Path | None:
    if not database_url.startswith("sqlite"):
        return None
    if database_url == "sqlite:///:memory:":
        return None
    if not database_url.startswith("sqlite:///"):
        return None
    raw_path = unquote(database_url[len("sqlite:///"):])
    if not raw_path:
        return None
    return Path(raw_path)


def describe_database_target(database_url: str) -> dict[str, str]:
    sqlite_path = sqlite_database_path(database_url)
    if sqlite_path:
        return {"db_kind": "sqlite", "db_target": str(sqlite_path)}
    parsed = urlsplit(database_url)
    host = parsed.hostname or "configured"
    database_name = parsed.path.lstrip("/") or "default"
    return {"db_kind": parsed.scheme or "unknown", "db_target": f"{host}/{database_name}"}


def _current_table_names() -> set[str]:
    return set(inspect(engine).get_table_names())


def _ensure_database_target_ready() -> None:
    validate_database_url(settings.database_url)
    sqlite_path = sqlite_database_path(settings.database_url)
    if not sqlite_path:
        return
    if sqlite_path.is_absolute():
        parent = sqlite_path.parent
        if parent and not parent.exists():
            if settings.is_production:
                raise RuntimeError(
                    f"SQLite parent directory does not exist: {parent}. Refusing to start with a fresh database target."
                )
            parent.mkdir(parents=True, exist_ok=True)
    if settings.is_production and not sqlite_path.exists():
        raise RuntimeError(
            f"SQLite database file not found at {sqlite_path}. Refusing to bootstrap a fresh production database."
        )


def _engine_kwargs(database_url: str) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "echo": False,
        "pool_pre_ping": True,
    }
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 120}
        if database_url != "sqlite:///:memory:":
            # File-backed SQLite behaves better here without a small QueuePool bottleneck.
            kwargs["poolclass"] = NullPool
    else:
        kwargs["connect_args"] = {}
    return kwargs


engine = create_engine(settings.database_url, **_engine_kwargs(settings.database_url))


if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=120000;")
        cursor.close()


def is_sqlite_locked_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    if "database is locked" in message or "database table is locked" in message:
        return True
    return isinstance(exc, PendingRollbackError) and "database is locked" in message


def commit_with_retry(
    session: Session,
    *,
    attempts: int = 5,
    initial_delay_seconds: float = 0.25,
) -> None:
    delay = initial_delay_seconds
    for attempt in range(attempts):
        try:
            session.commit()
            return
        except OperationalError as exc:
            if not is_sqlite_locked_error(exc) or attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 3.0)


def init_db() -> None:
    _ensure_database_target_ready()
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))

    existing_tables = _current_table_names()
    if not existing_tables:
        if settings.is_production:
            raise RuntimeError(
                "Database has no tables. Refusing to create a fresh production schema because DATABASE_URL may be wrong."
            )
        SQLModel.metadata.create_all(engine)
        existing_tables = _current_table_names()
    else:
        metadata_tables = set(SQLModel.metadata.tables.keys())
        if metadata_tables - existing_tables:
            SQLModel.metadata.create_all(engine)
            existing_tables = _current_table_names()

    missing_after_init = CRITICAL_TABLES - existing_tables
    if missing_after_init:
        raise RuntimeError(
            f"Database initialization incomplete. Missing critical tables: {', '.join(sorted(missing_after_init))}."
        )


def database_healthcheck() -> dict[str, object]:
    _ensure_database_target_ready()
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    existing_tables = _current_table_names()
    missing_critical = sorted(CRITICAL_TABLES - existing_tables)
    return {
        "database": "ok" if not missing_critical else "error",
        **describe_database_target(settings.database_url),
        "table_count": len(existing_tables),
        "critical_tables_ok": not missing_critical,
        "missing_tables": missing_critical,
    }


@contextmanager
def session_scope():
    session = Session(engine)
    try:
        yield session
        commit_with_retry(session)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
