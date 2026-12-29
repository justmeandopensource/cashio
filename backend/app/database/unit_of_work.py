"""One database transaction per request.

``unit_of_work`` is registered app-wide in ``main.py``. It ends the request's
transaction after the endpoint has returned and its response has been built,
but before the response is sent: commit for a write, rollback for a read or
for any exception. So a client that sees a success knows the write is saved,
and a client that sees an error knows nothing was.

Repositories and routers therefore call ``flush_and_expire`` (or nothing),
never ``db.commit()`` or ``db.rollback()``.
"""

from collections.abc import Iterator

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.database.audit import describe_request
from app.database.connection import get_db

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def unit_of_work(request: Request, db: Session = Depends(get_db)) -> Iterator[None]:
    """Must be declared with ``scope="function"``: a yield dependency with the
    default scope finishes after the response has been sent."""
    if request.method not in SAFE_METHODS:
        describe_request(db, request)
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    if not db.in_transaction():
        return  # never used, or already ended (integrity report, restore)
    if request.method in SAFE_METHODS:
        # Some reads put display values on loaded rows; those must not be saved.
        db.rollback()
    else:
        db.commit()


def flush_and_expire(db: Session) -> None:
    """Send the pending writes and reload every row on next use: what
    ``db.commit()`` does for the code after it, without ending the transaction."""
    db.flush()
    db.expire_all()
