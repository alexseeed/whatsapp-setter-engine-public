from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote

from sqlmodel import Session, SQLModel, create_engine

from .config import Settings


def _sqlite_path(database_url: str) -> Path | None:
    if not database_url.startswith("sqlite:///") or database_url == "sqlite:///:memory:":
        return None
    return Path(unquote(database_url[len("sqlite:///") :]))


def create_db_engine(settings: Settings):
    sqlite_path = _sqlite_path(settings.database_url)
    connect_args = {}
    if sqlite_path:
        if not sqlite_path.is_absolute():
            sqlite_path = Path.cwd() / sqlite_path
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        connect_args["check_same_thread"] = False
    return create_engine(settings.database_url, connect_args=connect_args)


def init_db(engine) -> None:
    SQLModel.metadata.create_all(engine)


@contextmanager
def session_scope(engine):
    with Session(engine) as session:
        yield session
