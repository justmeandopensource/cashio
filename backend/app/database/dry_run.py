"""Dry runs: ask what a write would do without saving it.

Put ``/dry-run`` in front of a write's path, for example
``POST /dry-run/ledger/1/transaction/expense``. The same endpoint runs with the
same checks, then ``unit_of_work`` rolls it back. So a dry run is refused for
the same reasons and with the same message as the real write.

It is a path and not a parameter on purpose. A server that has no dry run (an
older version after a rollback) ignores a parameter it does not know and would
save the write; an unknown path gives 404 and saves nothing.

It takes three parts: ``DryRunMiddleware`` takes the prefix off and marks the
request, ``IdempotentRoute`` replaces the answer with ``outcome``, and
``unit_of_work`` refuses routes that cannot do it and rolls back.
"""

import json

from fastapi import HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.model import Account, AuditLog, Ledger, MutualFund, PhysicalAsset

PREFIX = "/dry-run"
_FLAG = "cashio_dry_run"

# What to report before and after, per table. NAVs and prices are left out: a
# change of only those is not in the audit log.
_REPORTED = {
    Account: ("balance", "net_balance"),
    MutualFund: (
        "total_units", "average_cost_per_unit", "total_invested_cash", "total_realized_gain",
    ),
    PhysicalAsset: ("total_quantity", "average_cost_per_unit"),
}


class DryRunMiddleware:
    """Pure ASGI middleware: ``/dry-run/x`` is ``/x`` with a mark on it."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(PREFIX + "/"):
            scope = {
                **scope,
                "path": scope["path"].removeprefix(PREFIX),
                "raw_path": scope["raw_path"].removeprefix(PREFIX.encode()),
                _FLAG: True,
            }
        await self.app(scope, receive, send)


def is_dry_run(request: Request) -> bool:
    return request.scope.get(_FLAG, False)


def refuse_unless_supported(request: Request) -> None:
    if not getattr(request.scope["route"], "saves", False):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "This request has no dry run. Nothing was changed.",
        )


def _number(value) -> float | None:
    return None if value is None else float(value)


def _touched(db: Session, model: type, fields: tuple[str, ...]) -> list[dict]:
    """The rows of one table whose figures this request changed. The audit
    trigger has already logged every change in this transaction."""
    log = db.scalars(
        select(AuditLog)
        .where(
            AuditLog.request_id == db.info["audit"]["request_id"],
            AuditLog.table_name == model.__tablename__,
        )
        .order_by(AuditLog.audit_id)
    ).all()
    first: dict[int, dict | None] = {}  # values before the request; None: did not exist
    for entry in log:
        if entry.action == "insert":
            first[entry.row_pk] = None
        elif (known := first.setdefault(entry.row_pk, {})) is not None:
            first[entry.row_pk] = {**entry.before, **known}

    pk = model.__mapper__.primary_key[0].name
    rows = []
    for row_id, before in first.items():
        row = db.get(model, row_id)
        if row is None and before is None:
            continue  # made and removed again
        figures = {}
        for field in fields:
            after = None if row is None else getattr(row, field)
            was = None if before is None else before.get(field, after)
            figures[field] = {"before": _number(was), "after": _number(after)}
        if all(figure["before"] == figure["after"] for figure in figures.values()):
            continue
        ledger_id = before["ledger_id"] if row is None else row.ledger_id
        rows.append({
            pk: row_id,
            "name": before["name"] if row is None else row.name,
            "ledger_id": ledger_id,
            "currency_symbol": db.get(Ledger, ledger_id).currency_symbol,
            **figures,
        })
    return rows


def outcome(db: Session, response: Response) -> Response:
    """The answer to a dry run: the write's own answer as ``result``, and the
    figures it would change. The ids of new rows in ``result`` are not
    reserved; the real write gets others."""
    # What a commit would still do: send pending writes, check late constraints.
    db.flush()
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    db.expire_all()
    return JSONResponse({
        "dry_run": True,
        "result": json.loads(response.body) if response.body else None,
        **{
            model.__tablename__: _touched(db, model, fields)
            for model, fields in _REPORTED.items()
        },
    })
