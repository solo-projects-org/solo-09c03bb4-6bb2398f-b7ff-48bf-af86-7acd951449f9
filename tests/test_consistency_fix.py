"""Regression tests for the /api/trial save/consistency fix.

Covers the two defects called out in the task:

1. Two operators saving ``old`` and ``new`` separately with ``save: true``
   could lose one role because every save rewrote the whole pair from a
   stale read.  Now only roles present in the request are written, in one
   atomic transaction per request.
2. Trial-only reads could pair schemes and readings from different committed
   states.  Schemes + month readings are now loaded from one read snapshot;
   the snapshot does not block CSV imports.

Also covers write-failure handling (500 + previous schemes preserved) and the
unchanged API envelope.
"""
from __future__ import annotations

import json
import re
import threading
from decimal import Decimal
from pathlib import Path

import pytest

from app import create_app
from app.db import connect, get_db, init_db
from app.pricing import (
    Scheme,
    compute_trial,
    load_trial_snapshot,
    save_schemes,
)
import app.routes as routes

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
MAIN_SAMPLE = SAMPLES / "sample_readings_2026-11.csv"

TS_BASE = "2026-12-03 09:00:00"

OLD_BASE = Scheme(
    role="old",
    prices=tuple(Decimal("0.55") for _ in range(24)),
    threshold_kwh=Decimal("3000"),
    surcharge=Decimal("0.05"),
)
NEW_BASE = Scheme(
    role="new",
    prices=tuple(Decimal("0.90") for _ in range(24)),
    threshold_kwh=Decimal("2000"),
    surcharge=Decimal("0.15"),
)
OLD_PART = {
    "prices": ["1.11"] * 24,
    "threshold_kwh": "500",
    "surcharge": "0.2",
}
NEW_PART = {
    "prices": ["2.22"] * 24,
    "threshold_kwh": "700",
    "surcharge": "0.3",
}


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {"TESTING": True, "DB_PATH": str(tmp_path / "test-energy.db"), "SECRET_KEY": "t"}
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def upload_main(client):
    with MAIN_SAMPLE.open("rb") as fh:
        resp = client.post(
            "/import",
            data={"month": "2026-11", "file": (fh, MAIN_SAMPLE.name)},
            content_type="multipart/form-data",
        )
    assert resp.status_code == 302, resp.data.decode()[:500]


def seed_baseline(app):
    with app.app_context():
        save_schemes(get_db(), OLD_BASE, NEW_BASE, TS_BASE)


def scheme_rows(app):
    with app.app_context():
        conn = get_db()
        return {r["role"]: dict(r) for r in conn.execute("SELECT * FROM schemes")}


# ---------------------------------------------------------------------------
# save: true writes only the roles present in the request
# ---------------------------------------------------------------------------

def test_api_save_old_only_preserves_saved_new(client, app):
    upload_main(client)
    seed_baseline(app)
    before = scheme_rows(app)
    assert before["new"]["prices_json"] == json.dumps(["0.90"] * 24)
    new_updated_before = before["new"]["updated_at"]

    resp = client.post(
        "/api/trial", json={"month": "2026-11", "save": True, "old": OLD_PART}
    )
    assert resp.status_code == 200, resp.data.decode()
    body = resp.get_json()
    # Response envelope is unchanged.
    assert set(body) == {"month", "expected_hours", "reading_rows", "summary", "meters"}
    assert body["month"] == "2026-11"
    assert body["reading_rows"] == 5016

    after = scheme_rows(app)
    assert json.loads(after["old"]["prices_json"])[0] == "1.11"
    assert after["old"]["threshold_kwh"] == "500"
    assert after["old"]["surcharge"] == "0.2"
    assert after["old"]["updated_at"] != TS_BASE
    # The omitted new role is untouched, including its update timestamp.
    assert after["new"]["prices_json"] == json.dumps(["0.90"] * 24)
    assert after["new"]["threshold_kwh"] == "2000"
    assert after["new"]["surcharge"] == "0.15"
    assert after["new"]["updated_at"] == new_updated_before == TS_BASE

    # The GET page now renders the merged effective pair from storage.
    page = client.get("/trial?month=2026-11")
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert re.search(r'name="old_p0"[^>]*value="1\.11"', text)
    assert re.search(r'name="new_p0"[^>]*value="0\.90"', text)


def test_api_save_new_only_preserves_saved_old(client, app):
    upload_main(client)
    seed_baseline(app)

    # First operator saves old-only.
    r1 = client.post(
        "/api/trial", json={"month": "2026-11", "save": True, "old": OLD_PART}
    )
    assert r1.status_code == 200

    # Second operator saves new-only; it must not revert old.
    r2 = client.post(
        "/api/trial", json={"month": "2026-11", "save": True, "new": NEW_PART}
    )
    assert r2.status_code == 200

    rows = scheme_rows(app)
    assert json.loads(rows["old"]["prices_json"])[0] == "1.11"
    assert rows["old"]["threshold_kwh"] == "500"
    assert json.loads(rows["new"]["prices_json"])[0] == "2.22"
    assert rows["new"]["threshold_kwh"] == "700"
    assert rows["new"]["surcharge"] == "0.3"


def test_concurrent_partial_saves_both_roles_persist(app, monkeypatch):
    """Forced overlap: both requests are inside the save call at once."""
    seed_baseline(app)
    barrier = threading.Barrier(2, timeout=15)
    real_save_roles = routes.save_roles

    def synchronized_save_roles(conn, schemes, now_text):
        barrier.wait()
        return real_save_roles(conn, schemes, now_text)

    monkeypatch.setattr(routes, "save_roles", synchronized_save_roles)

    outcomes: dict[str, object] = {}
    errors: list[str] = []

    def post(payload_key: str, payload: dict):
        try:
            c = app.test_client()
            resp = c.post("/api/trial", json=payload)
            outcomes[payload_key] = (resp.status_code, resp.get_json())
        except Exception as exc:  # pragma: no cover - reported as failure
            errors.append(f"{payload_key}: {exc!r}")

    t_old = threading.Thread(
        target=post,
        args=("old", {"month": "2026-11", "save": True, "old": OLD_PART}),
    )
    t_new = threading.Thread(
        target=post,
        args=("new", {"month": "2026-11", "save": True, "new": NEW_PART}),
    )
    t_old.start()
    t_new.start()
    t_old.join(timeout=30)
    t_new.join(timeout=30)
    assert not t_old.is_alive() and not t_new.is_alive()
    assert not errors, errors
    assert outcomes["old"][0] == 200
    assert outcomes["new"][0] == 200

    rows = scheme_rows(app)
    assert json.loads(rows["old"]["prices_json"])[0] == "1.11"
    assert json.loads(rows["new"]["prices_json"])[0] == "2.22"


# ---------------------------------------------------------------------------
# Trial-only: no persistence; unspecified schemes + readings share a snapshot
# ---------------------------------------------------------------------------

def test_trial_only_partial_payload_does_not_save_and_merges_snapshot(client, app):
    upload_main(client)
    seed_baseline(app)
    before = scheme_rows(app)

    resp = client.post(
        "/api/trial",
        json={
            "month": "2026-11",
            "old": {
                "prices": ["9.99"] * 24,
                "threshold_kwh": "0",
                "surcharge": "0",
            },
            # no "new", no "save" -> saved NEW_BASE must be used
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()

    # Nothing was persisted.
    after = scheme_rows(app)
    assert after["old"]["updated_at"] == before["old"]["updated_at"] == TS_BASE
    assert after["new"]["updated_at"] == before["new"]["updated_at"] == TS_BASE

    # The response must equal the engine evaluated on the shared snapshot:
    # request old override + committed saved new + same readings grouping.
    with app.app_context():
        conn = get_db()
        snap_old, snap_new, _, grouped = load_trial_snapshot(conn, "2026-11")
        assert snap_new.prices[0] == Decimal("0.90")
        expected = compute_trial(
            conn,
            "2026-11",
            Scheme("old", tuple(Decimal("9.99") for _ in range(24)), Decimal("0"), Decimal("0")),
            snap_new,
            grouped=grouped,
        )
    assert data["summary"]["old_total"] == str(expected.old_total)
    assert data["summary"]["new_total"] == str(expected.new_total)
    assert data["reading_rows"] == expected.reading_rows == 5016


def test_explicit_save_false_never_writes(client, app):
    seed_baseline(app)
    before = scheme_rows(app)
    resp = client.post(
        "/api/trial",
        json={"month": "2026-11", "save": False, "old": OLD_PART, "new": NEW_PART},
    )
    assert resp.status_code == 200
    after = scheme_rows(app)
    assert after["old"]["updated_at"] == before["old"]["updated_at"]
    assert after["new"]["updated_at"] == before["new"]["updated_at"]
    assert json.loads(after["old"]["prices_json"])[0] == "0.55"
    assert json.loads(after["new"]["prices_json"])[0] == "0.90"


def test_read_snapshot_pins_view_but_allows_concurrent_import(app):
    db_path = app.config["DB_PATH"]
    reader = connect(db_path)
    writer = connect(db_path)
    try:
        init_db(reader)
        init_db(writer)
        writer.execute(
            "INSERT INTO readings (meter_id, hour_start, month, wh, updated_at) "
            "VALUES ('M1', '2026-11-01 00:00:00', '2026-11', 100, 't')"
        )
        writer.commit()

        from app.pricing import read_snapshot, load_month_rows

        with read_snapshot(reader):
            first = load_month_rows(reader, "2026-11")
            assert len(first["M1"]) == 1

            # A supplementary batch commits from another connection while the
            # read snapshot is open (WAL readers must not block writers).
            writer.execute(
                "INSERT INTO readings (meter_id, hour_start, month, wh, updated_at) "
                "VALUES ('M1', '2026-11-01 01:00:00', '2026-11', 200, 't')"
            )
            writer.commit()

            pinned = load_month_rows(reader, "2026-11")
            assert len(pinned["M1"]) == 1  # snapshot stays fixed

        fresh = load_month_rows(reader, "2026-11")
        assert len(fresh["M1"]) == 2  # the supplement is visible afterwards
    finally:
        reader.close()
        writer.close()


# ---------------------------------------------------------------------------
# Write failures: error reported, previous schemes remain effective
# ---------------------------------------------------------------------------

def _install_failing_new_trigger(app):
    """Force the SECOND role upsert (new) to fail mid-transaction."""
    with app.app_context():
        conn = get_db()
        save_schemes(conn, OLD_BASE, NEW_BASE, TS_BASE)
        conn.execute(
            """
            CREATE TRIGGER fail_new_scheme_update
            BEFORE UPDATE ON schemes
            WHEN NEW.role = 'new'
            BEGIN
                SELECT RAISE(ABORT, 'injected write failure');
            END
            """
        )
        conn.commit()


def test_api_save_failure_returns_500_and_preserves_previous(client, app):
    _install_failing_new_trigger(app)

    resp = client.post(
        "/api/trial",
        json={"month": "2026-11", "save": True, "old": OLD_PART, "new": NEW_PART},
    )
    assert resp.status_code == 500
    body = resp.get_json()
    assert body and "error" in body
    assert "保存失败" in body["error"]

    rows = scheme_rows(app)
    # The old-row upsert that preceded the failing new-row write was rolled
    # back together with the whole request transaction.
    assert json.loads(rows["old"]["prices_json"])[0] == "0.55"
    assert rows["old"]["updated_at"] == TS_BASE
    assert json.loads(rows["new"]["prices_json"])[0] == "0.90"
    assert rows["new"]["updated_at"] == TS_BASE

    # The database is still usable for trial-only reads.
    ok = client.post("/api/trial", json={"month": "2026-11"})
    assert ok.status_code == 200


def test_html_save_failure_renders_error_and_preserves_previous(client, app):
    _install_failing_new_trigger(app)

    form = {"month": "2026-11"}
    for h in range(24):
        form[f"old_p{h}"] = "1.11"
        form[f"new_p{h}"] = "2.22"
    form["old_threshold"] = "500"
    form["old_surcharge"] = "0.2"
    form["new_threshold"] = "700"
    form["new_surcharge"] = "0.3"

    resp = client.post("/trial", data=form)
    assert resp.status_code == 500
    text = resp.get_data(as_text=True)
    assert "方案保存失败" in text
    assert "保持不变" in text

    rows = scheme_rows(app)
    assert json.loads(rows["old"]["prices_json"])[0] == "0.55"
    assert json.loads(rows["new"]["prices_json"])[0] == "0.90"


def test_invalid_scheme_still_400_and_does_not_touch_storage(client, app):
    seed_baseline(app)
    before = scheme_rows(app)
    resp = client.post(
        "/api/trial",
        json={
            "month": "2026-11",
            "save": True,
            "old": {"prices": ["-1"] * 24, "threshold_kwh": "1", "surcharge": "0"},
        },
    )
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["error"] == "方案参数无效" and body["errors"]
    after = scheme_rows(app)
    assert after["old"]["updated_at"] == before["old"]["updated_at"]
