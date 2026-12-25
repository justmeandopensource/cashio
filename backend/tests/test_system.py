"""System endpoints: backup and restore access (item 1a) and the maintenance
gate that closes the API while a restore runs (item 1c).

Every backup and restore endpoint takes a browser login only: a leaked API
token must not be able to download a dump, or upload and restore one. The
backup -> restore round trip itself is not run here (it needs pg_dump, a
worker thread and a database swap); file handling around it is.
"""

import gzip
import os

import pytest

from tests.support import factories as f
from tests.support.env import ENV

BACKUP_ENDPOINTS = [
    ("POST", "/api/system/upload-backup"),
    ("POST", "/api/system/backup"),
    ("GET", "/api/system/backups"),
    ("POST", "/api/system/restore/some.sql.gz"),
    ("DELETE", "/api/system/backups/some.sql.gz"),
    ("GET", "/api/system/download-backup/some.sql.gz"),
    ("GET", "/api/system/restore-status"),
    ("POST", "/api/system/restore-status/reset"),
    ("POST", "/api/system/verify-backup"),
]


@pytest.fixture
def backup_dir():
    """The temp BACKUP_DIR, emptied again afterwards."""
    yield ENV.backup_dir
    for name in os.listdir(ENV.backup_dir):
        os.remove(ENV.backup_dir / name)


def _dump(text=b"-- PostgreSQL database dump complete\n"):
    return gzip.compress(text)


# -- who may use them -----------------------------------------------------------


@pytest.mark.parametrize("credentials", ["none", "api-key", "api-key-as-bearer"])
@pytest.mark.parametrize("method, path", BACKUP_ENDPOINTS, ids=[p for _, p in BACKUP_ENDPOINTS])
def test_backup_endpoints_refuse_everything_but_a_browser_login(
    world, db, backup_dir, credentials, method, path
):
    from app.routers import system_router

    keyed = f.api_key_for(world.api)
    keyed.get("/ledger/list")  # the key itself is good
    headers = {
        "none": {},
        "api-key": keyed.headers,
        "api-key-as-bearer": {"Authorization": f"Bearer {keyed.headers['X-API-Key']}"},
    }[credentials]
    (backup_dir / "some.sql.gz").write_bytes(_dump())
    with db.unchanged():
        world.api.with_headers(headers).request(method, path, expect=401)
    # Nothing started, nothing deleted.
    assert system_router.restore_status.state == "idle"
    assert os.listdir(backup_dir) == ["some.sql.gz"]


def test_browser_login_can_list_backups_and_read_the_status(world, backup_dir):
    assert world.api.get("/api/system/backups") == []
    status = world.api.get("/api/system/restore-status")
    assert (status["state"], status["error"]) == ("idle", None)
    checks = world.api.post("/api/system/verify-backup")
    assert checks["backup_dir"] == str(backup_dir) and checks["backup_count"] == 0


# -- backup files ---------------------------------------------------------------


def test_upload_list_download_delete(world, backup_dir):
    api = world.api
    content = _dump()
    uploaded = api.post("/api/system/upload-backup",
                        files={"file": ("cashio_backup_2026-01-01_00-00-00.sql.gz", content)})
    assert uploaded == {"message": "File uploaded successfully",
                        "filename": "cashio_backup_2026-01-01_00-00-00.sql.gz"}
    api.post("/api/system/upload-backup", files={"file": ("cashio_backup_2026-02-01_00-00-00.sql.gz", content)})
    # Newest first.
    assert api.get("/api/system/backups") == [
        "cashio_backup_2026-02-01_00-00-00.sql.gz", "cashio_backup_2026-01-01_00-00-00.sql.gz"]
    downloaded = api.get("/api/system/download-backup/cashio_backup_2026-01-01_00-00-00.sql.gz", raw=True)
    assert downloaded.content == content
    api.delete("/api/system/backups/cashio_backup_2026-01-01_00-00-00.sql.gz")
    assert api.get("/api/system/backups") == ["cashio_backup_2026-02-01_00-00-00.sql.gz"]


def test_upload_refusals(world, backup_dir):
    api = world.api
    api.post("/api/system/upload-backup", files={"file": ("notes.txt", b"hello")}, expect=400)
    api.post("/api/system/upload-backup", files={"file": ("plain.sql.gz", b"not gzip at all")}, expect=400)
    api.post("/api/system/upload-backup", files={"file": ("same.sql.gz", _dump())})
    api.post("/api/system/upload-backup", files={"file": ("same.sql.gz", _dump())}, expect=409)
    # A path in the filename is cut down to its last part.
    sneaky = api.post("/api/system/upload-backup", files={"file": ("../../escape.sql.gz", _dump())})
    assert sneaky["filename"] == "escape.sql.gz"
    assert sorted(os.listdir(backup_dir)) == ["escape.sql.gz", "same.sql.gz"]
    api.post("/api/system/upload-backup", expect=422)


def test_missing_and_malformed_backup_names(world, db, backup_dir):
    api = world.api
    with db.unchanged():
        api.post("/api/system/restore/missing.sql.gz", expect=404)
        api.post("/api/system/restore/not-a-dump.txt", expect=400)
        api.get("/api/system/download-backup/missing.sql.gz", expect=404)
        api.get("/api/system/download-backup/..hidden.sql.gz", expect=400)
        api.delete("/api/system/backups/missing.sql.gz", expect=404)
    from app.maintenance import maintenance

    assert maintenance.active is False


def test_status_reset(world):
    from app.routers import system_router

    system_router.restore_status = system_router.RestoreState(
        state="restore_failed", message="Restore failed", error="boom")
    assert world.api.get("/api/system/restore-status")["error"] == "boom"
    world.api.post("/api/system/restore-status/reset")
    assert world.api.get("/api/system/restore-status")["state"] == "idle"
    system_router.restore_status = system_router.RestoreState(state="restoring", message="busy")
    world.api.post("/api/system/restore-status/reset", expect=409)


# -- NAV update --------------------------------------------------------------------


def test_nav_update_status_accepts_an_api_key(world, client):
    keyed = f.api_key_for(world.api)
    for api in (world.api, keyed):
        status = api.get("/api/system/nav-update/status")
        assert (status["status"], status["ledgers"]) == ("idle", [])
    assert client.get("/api/system/nav-update/status").status_code == 401
    assert client.post("/api/system/nav-update/run").status_code == 401


def test_nav_update_run_answers_202_with_the_run_state(world, monkeypatch):
    """The job itself is stubbed: it would go to the network."""
    from app.routers import system_router
    from app.services.auto_nav_update_service import JobRunState

    calls = []

    async def fake_trigger():
        calls.append(1)
        return JobRunState(status="running", triggered_by="manual")

    monkeypatch.setattr(system_router, "trigger_manual_run", fake_trigger)
    body = world.api.post("/api/system/nav-update/run", expect=202)
    assert (body["status"], body["triggered_by"]) == ("running", "manual") and calls == [1]


# -- maintenance gate ----------------------------------------------------------------


def test_restore_in_progress_closes_the_api(world, db, client):
    from app.maintenance import maintenance

    w = world
    maintenance.begin()
    with db.unchanged():
        for method, path in (
            ("GET", "/api/health"),
            ("GET", "/ledger/list"),
            ("GET", f"/ledger/{w.uk}/accounts"),
            ("POST", f"/ledger/{w.uk}/transaction/expense"),
            ("POST", "/user/login"),
            ("POST", "/api/system/restore-status"),  # only GET is let through
        ):
            response = w.api.request(method, path, expect=503, raw=True)
            assert response.headers["retry-after"] == "5"
            assert response.json() == {"detail": "Database restore in progress. Try again shortly."}
        # The status endpoint stays reachable, so the UI can follow the restore.
        assert w.api.get("/api/system/restore-status")["state"] == "idle"
        assert client.get("/api/system/restore-status").status_code == 401
    maintenance.end()
    assert w.api.get("/ledger/list")[0]["ledger_id"] == w.uk


def test_during_the_database_swap_nothing_passes(world):
    from app.maintenance import maintenance

    maintenance.begin()
    maintenance.set_exclusive(True)
    world.api.get("/api/system/restore-status", expect=503)
    maintenance.set_exclusive(False)
    world.api.get("/api/system/restore-status")
    maintenance.end()
    world.api.get("/api/health")


def test_gate_is_open_again_for_the_next_test(world):
    """A test that fails with the gate closed must not take the rest down with it."""
    from app.maintenance import maintenance

    assert maintenance.active is False
    world.api.get("/api/health")


# -- data routes need a login ----------------------------------------------------------


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/user/me"),
        ("GET", "/ledger/list"),
        ("POST", "/ledger/create"),
        ("GET", "/ledger/1"),
        ("GET", "/ledger/1/accounts"),
        ("POST", "/ledger/1/account/create"),
        ("GET", "/ledger/1/transactions"),
        ("POST", "/ledger/1/transaction/income"),
        ("POST", "/ledger/1/transaction/transfer"),
        ("PUT", "/ledger/1/transaction/1"),
        ("DELETE", "/ledger/1/transaction/1"),
        ("GET", "/ledger/transfer/00000000-0000-4000-8000-000000000000"),
        ("GET", "/category/list"),
        ("POST", "/category/create"),
        ("GET", "/tags/search?query=a"),
        ("GET", "/search?q=a"),
        ("GET", "/ledger/1/mutual-funds"),
        ("POST", "/ledger/1/mf-transaction/buy"),
        ("DELETE", "/ledger/1/mf-transaction/1"),
        ("GET", "/ledger/1/physical-assets"),
        ("POST", "/ledger/1/asset-transaction/buy"),
        ("GET", "/ledger/1/net-worth"),
        ("GET", "/ledger/1/integrity"),
    ],
)
def test_data_routes_need_a_login(world, db, client, method, path):
    with db.unchanged():
        response = client.request(method, path)
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
