from pathlib import Path

import pytest
from sqlalchemy.pool import NullPool

from whatsapp_setter_engine.config import Settings
from whatsapp_setter_engine.db import _engine_kwargs, describe_database_target, sqlite_database_path, validate_database_url


def test_runtime_validation_rejects_relative_sqlite_database_urls():
    with pytest.raises(RuntimeError):
        validate_database_url("sqlite:///./whatsapp_setter_engine.db")


def test_settings_accept_absolute_sqlite_database_urls():
    settings = Settings(database_url="sqlite:////data/whatsapp_setter_engine.db")
    assert settings.database_url == "sqlite:////data/whatsapp_setter_engine.db"


def test_sqlite_database_path_parses_absolute_urls():
    assert sqlite_database_path("sqlite:////data/whatsapp_setter_engine.db") == Path(
        "/data/whatsapp_setter_engine.db"
    )


def test_database_descriptor_hides_credentials_for_network_databases():
    descriptor = describe_database_target("postgresql://user:secret@example.com:5432/setter")
    assert descriptor["db_kind"] == "postgresql"
    assert descriptor["db_target"] == "example.com/setter"


def test_file_sqlite_uses_nullpool_to_avoid_queuepool_exhaustion():
    kwargs = _engine_kwargs("sqlite:////data/whatsapp_setter_engine.db")

    assert kwargs["poolclass"] is NullPool
    assert kwargs["connect_args"] == {"check_same_thread": False, "timeout": 120}


def test_in_memory_sqlite_skips_nullpool():
    kwargs = _engine_kwargs("sqlite:///:memory:")

    assert "poolclass" not in kwargs
    assert kwargs["connect_args"] == {"check_same_thread": False, "timeout": 120}
