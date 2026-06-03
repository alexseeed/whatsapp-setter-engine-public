from sqlalchemy.exc import PendingRollbackError

from whatsapp_setter_engine.db import is_sqlite_locked_error


def test_pending_rollback_after_sqlite_lock_is_retryable():
    exc = PendingRollbackError(
        "This Session's transaction has been rolled back. "
        "Original exception was: (sqlite3.OperationalError) database is locked"
    )

    assert is_sqlite_locked_error(exc) is True

