"""The integrity report as a test oracle.

``report`` and ``assert_integrity_clean`` use the HTTP endpoint (mid-test
checks, and inside the known-bug tests). ``ledger_reports`` calls the service
directly for the guard that runs after every test, for every ledger of every
user.
"""

import re
from pathlib import Path

from tests.support.api import Api

SERVICE_FILE = (
    Path(__file__).resolve().parents[2] / "app" / "services" / "integrity_service.py"
)

# Every finding is emitted as out.error("code", ...) / out.warning("code", ...).
_EMIT = re.compile(r"out\.(error|warning)\(\s*\"([a-z_]+)\"")


def codes_in_service() -> dict[str, str]:
    """{finding code: severity}, parsed from integrity_service.py."""
    found: dict[str, str] = {}
    for severity, code in _EMIT.findall(SERVICE_FILE.read_text()):
        assert found.setdefault(code, severity) == severity, f"{code} has two severities"
    return found


def report(api: Api, ledger_id: int) -> dict:
    return api.get(f"/ledger/{ledger_id}/integrity")


def by_code(api: Api, ledger_id: int) -> dict[str, int]:
    return report(api, ledger_id)["summary"]["by_code"]


def findings(rep: dict, code: str) -> list[dict]:
    return [f for f in rep["findings"] if f["code"] == code]


def assert_integrity_clean(api: Api, ledger_id: int, warnings: dict[str, int] | None = None) -> dict:
    """No errors, and exactly the given warnings (none by default)."""
    rep = report(api, ledger_id)
    summary = rep["summary"]
    assert summary["by_code"] == (warnings or {}), _describe(rep)
    assert rep["ok"] is True and summary["errors"] == 0, _describe(rep)
    return rep


def _describe(rep: dict) -> str:
    lines = [f"integrity report for ledger {rep['ledger_id']}: {rep['summary']['by_code']}"]
    for f in rep["findings"][:10]:
        lines.append(
            f"  {f['severity']} {f['code']} {f['entity']['type']} {f['entity']['id']}: "
            f"{f['message']} (stored {f['stored']}, expected {f['expected']}) {f['details']}"
        )
    return "\n".join(lines)


def ledger_reports() -> list:
    """An IntegrityReport for every ledger in the database (service call, no HTTP)."""
    from app.database.connection import SessionLocal
    from app.models.model import Ledger
    from app.services.integrity_service import build_integrity_report

    db = SessionLocal()
    try:
        ledger_ids = [row[0] for row in db.query(Ledger.ledger_id).order_by(Ledger.ledger_id)]
        return [build_integrity_report(db, ledger_id) for ledger_id in ledger_ids]
    finally:
        db.close()


def guard_problems(expected_warnings: dict[str, int]) -> list[str]:
    """What the after-test guard objects to: any error, and any warning count
    that differs from what the test declared (summed over all ledgers)."""
    severity = codes_in_service()
    problems: list[str] = []
    seen: dict[str, int] = {}
    for rep in ledger_reports():
        for code, count in rep.summary.by_code.items():
            if severity.get(code) == "warning":
                seen[code] = seen.get(code, 0) + count
        for finding in rep.findings:
            if finding.severity == "error" and len(problems) < 15:
                problems.append(
                    f"ledger {rep.ledger_id}: error {finding.code} on "
                    f"{finding.entity.type} {finding.entity.id}: {finding.message} "
                    f"(stored {finding.stored}, expected {finding.expected})"
                )
    for code in sorted(set(seen) | set(expected_warnings)):
        if seen.get(code, 0) != expected_warnings.get(code, 0):
            problems.append(
                f"warning {code}: found {seen.get(code, 0)}, the test declared "
                f"{expected_warnings.get(code, 0)} (@pytest.mark.expect_warnings)"
            )
    return problems
