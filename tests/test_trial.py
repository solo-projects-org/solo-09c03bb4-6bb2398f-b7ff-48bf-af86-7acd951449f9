"""End-to-end / contract tests for the tariff trial application.

Run with the local dependency target on PATH:
    PYTHONPATH=/workspace/.pydeps python3 -m pytest tests/ -q
"""
from __future__ import annotations

import io
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app import create_app
from app.importing import parse_csv
from app.pricing import Scheme, compute_trial, expected_hours_for_month

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
MAIN_SAMPLE = SAMPLES / "sample_readings_2026-11.csv"
INVALID_SAMPLE = SAMPLES / "invalid_example.csv"
CORRECTION_SAMPLE = SAMPLES / "correction_2026-11.csv"


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {"TESTING": True, "DB_PATH": str(tmp_path / "test-energy.db"), "SECRET_KEY": "t"}
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def upload_file(client, path: Path, month: str | None = None):
    data = {"month": month} if month else {}
    with path.open("rb") as fh:
        data["file"] = (fh, path.name)
        return client.post("/import", data=data, content_type="multipart/form-data")


def month_hour_keys(month: str) -> list[str]:
    year, mon = (int(x) for x in month.split("-"))
    first = datetime(year, mon, 1)
    if mon == 12:
        nxt = datetime(year + 1, 1, 1)
    else:
        nxt = datetime(year, mon + 1, 1)
    days = (nxt - first).days
    return [
        (first + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S")
        for h in range(days * 24)
    ]


def write_csv(path: Path, rows: list[tuple[str, str, str]], header=("表号", "时间", "电量(Wh)")):
    lines = [",".join(header)]
    lines.extend(",".join(r) for r in rows)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Pages / static
# ---------------------------------------------------------------------------

def test_healthz_and_empty_home(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}

    home = client.get("/")
    assert home.status_code == 200
    assert "导入自然月抄表 CSV".encode() in home.data
    assert "还没有抄表读数".encode() in home.data

    trial = client.get("/trial")
    assert trial.status_code == 200
    assert "还没有任何月份".encode() in trial.data


def test_sample_file_download_whitelist(client):
    resp = client.get("/samples/sample_readings_2026-11.csv")
    assert resp.status_code == 200
    assert resp.data.startswith("表号,时间,电量(Wh)".encode("utf-8"))
    assert b"M001,2026-11-01 00:00:00" in resp.data
    assert "attachment" in resp.headers["Content-Disposition"]

    assert client.get("/samples/../../etc/passwd").status_code == 404
    assert client.get("/samples/does-not-exist.csv").status_code == 404


# ---------------------------------------------------------------------------
# Import: success, atomic rejection, upsert correction
# ---------------------------------------------------------------------------

def test_main_sample_import_and_missing_status(client, app):
    resp = upload_file(client, MAIN_SAMPLE, month="2026-11")
    assert resp.status_code == 302, resp.data.decode()[:500]
    assert "/trial?month=2026-11" in resp.headers["Location"]

    with app.app_context():
        from app.db import get_db

        conn = get_db()
        total = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
        assert total == 5016
        counts = {
            r["meter_id"]: r["c"]
            for r in conn.execute(
                "SELECT meter_id, COUNT(*) c FROM readings GROUP BY meter_id"
            )
        }
        assert counts["M001"] == 720
        assert counts["M006"] == 720
        assert counts["M007"] == 696  # 2026-11-15 (24 h) omitted

        batch = conn.execute(
            "SELECT * FROM import_batches WHERE status='success' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert batch["inserted"] == 5016
        assert batch["month"] == "2026-11"

    page = client.get("/trial?month=2026-11")
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "试算结果 · 2026-11" in text
    assert "M007" in text and "漏报" in text and "不试算" in text
    # Default schemes produce money figures for complete meters.
    assert "M001" in text and "¥" in text


def test_invalid_batch_rejected_and_old_data_unchanged(client, app, tmp_path):
    # Seed a small valid batch first.
    seed = tmp_path / "seed.csv"
    write_csv(
        seed,
        [
            ("MSEED", "2026-11-01 00:00:00", "100"),
            ("MSEED", "2026-11-01 01:00:00", "200"),
        ],
    )
    assert upload_file(client, seed, month="2026-11").status_code == 302

    with app.app_context():
        from app.db import get_db

        conn = get_db()
        before = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
        seed_wh = conn.execute(
            "SELECT wh FROM readings WHERE meter_id='MSEED' AND hour_start='2026-11-01 00:00:00'"
        ).fetchone()["wh"]
        assert seed_wh == 100

    # The invalid sample has a negative Wh on its 5th data row.
    resp = upload_file(client, INVALID_SAMPLE, month="2026-11")
    assert resp.status_code == 400
    body = resp.get_data(as_text=True)
    assert "整批已退回" in body
    assert "第 5 行" in body and "非负整数" in body

    with app.app_context():
        from app.db import get_db

        conn = get_db()
        after = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
        assert after == before  # no partial write
        # The valid-looking rows inside the rejected file must not exist.
        assert conn.execute(
            "SELECT COUNT(*) c FROM readings WHERE meter_id='M901'"
        ).fetchone()["c"] == 0
        rejected = conn.execute(
            "SELECT status, error_summary FROM import_batches WHERE status='rejected'"
        ).fetchall()
        assert len(rejected) >= 1
        assert "第5行" in rejected[0]["error_summary"]
        assert "-50" in rejected[0]["error_summary"]


def test_correction_then_idempotent_reupload(client, app):
    assert upload_file(client, MAIN_SAMPLE, month="2026-11").status_code == 302

    with app.app_context():
        from app.db import get_db

        conn = get_db()
        old_value = conn.execute(
            "SELECT wh FROM readings WHERE meter_id='M001' AND hour_start='2026-11-03 09:00:00'"
        ).fetchone()["wh"]
        assert old_value != 1500

    # Correction file carries no month -> inferred from the rows.
    resp = upload_file(client, CORRECTION_SAMPLE)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/trial?month=2026-11")

    with app.app_context():
        from app.db import get_db

        conn = get_db()
        assert conn.execute(
            "SELECT wh FROM readings WHERE meter_id='M001' AND hour_start='2026-11-03 09:00:00'"
        ).fetchone()["wh"] == 1500
        batch = conn.execute(
            "SELECT inserted, updated, unchanged FROM import_batches "
            "WHERE filename='correction_2026-11.csv' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert batch["updated"] == 3
        assert batch["inserted"] == 0

    # Re-upload identical correction -> all unchanged, still a success batch.
    assert upload_file(client, CORRECTION_SAMPLE).status_code == 302
    with app.app_context():
        from app.db import get_db

        conn = get_db()
        batch = conn.execute(
            "SELECT inserted, updated, unchanged FROM import_batches "
            "WHERE filename='correction_2026-11.csv' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert batch["unchanged"] == 3
        assert batch["updated"] == 0


def test_supplement_completes_missing_meter(client, app):
    assert upload_file(client, MAIN_SAMPLE, month="2026-11").status_code == 302
    supp = SAMPLES / "supplement_2026-11.csv"
    assert upload_file(client, supp).status_code == 302

    result_resp = client.post(
        "/api/trial",
        json={
            "month": "2026-11",
            "old": {"prices": ["0.5"] * 24, "threshold_kwh": "999999", "surcharge": "0"},
            "new": {"prices": ["0.5"] * 24, "threshold_kwh": "999999", "surcharge": "0"},
        },
    )
    assert result_resp.status_code == 200
    data = result_resp.get_json()
    m7 = next(m for m in data["meters"] if m["meter_id"] == "M007")
    assert m7["status"] == "complete"
    assert m7["missing_hours"] == 0
    assert m7["reported_hours"] == 720


# ---------------------------------------------------------------------------
# Parsing unit checks
# ---------------------------------------------------------------------------

def test_parse_rejects_each_invalid_shape():
    def parse(content: str, month=None):
        return parse_csv(io.BytesIO(content.encode("utf-8")), "t.csv", month)

    base = "表号,时间,电量(Wh)\n"

    bad_negative = parse(base + "M1,2026-11-01 00:00:00,-3\n")
    assert bad_negative.errors and "非负整数" in bad_negative.errors[0][1]

    bad_float = parse(base + "M1,2026-11-01 00:00:00,12.5\n")
    assert any("非负整数" in msg for _, msg in bad_float.errors)

    bad_minute = parse(base + "M1,2026-11-01 00:30:00,10\n")
    assert any("整点" in msg for _, msg in bad_minute.errors)

    bad_time = parse(base + "M1,not-a-time,10\n")
    assert any("时间格式" in msg for _, msg in bad_time.errors)

    out_of_month = parse(base + "M1,2026-12-01 00:00:00,10\n", month="2026-11")
    assert any("不一致" in msg for _, msg in out_of_month.errors)

    multi_month = parse(
        base + "M1,2026-11-01 00:00:00,10\nM1,2026-12-01 00:00:00,10\n"
    )
    assert multi_month.errors and "多个自然月" in multi_month.errors[-1][1]

    missing_col_content = "表号,时间\nM1,2026-11-01 00:00:00\n"
    with pytest.raises(Exception):
        parse_csv(io.BytesIO(missing_col_content.encode("utf-8")), "x.csv")

    empty_file = b""
    with pytest.raises(Exception):
        parse_csv(io.BytesIO(empty_file), "x.csv")

    # Conflicting duplicate key inside one file.
    dup_conflict = parse(
        base
        + "M1,2026-11-01 00:00:00,100\n"
        + "M1,2026-11-01 00:00:00,200\n"
    )
    assert any("冲突" in msg for _, msg in dup_conflict.errors)

    # Identical duplicate rows are deduplicated, not rejected.
    dup_same = parse(
        base
        + "M1,2026-11-01 00:00:00,100\n"
        + "M1,2026-11-01 00:00:00,100\n"
    )
    assert dup_same.ok and len(dup_same.records) == 1
    assert dup_same.duplicate_identical == 1


def test_iso_offset_timestamp_converted_to_beijing():
    batch = parse_csv(
        io.BytesIO(
            "表号,时间,电量(Wh)\nM1,2026-11-01T00:00:00+00:00,100\n".encode()
        ),
        "t.csv",
        selected_month="2026-11",
    )
    assert batch.ok
    # 2026-11-01 00:00 UTC == 2026-11-01 08:00 Beijing.
    assert batch.records[0].hour_key == "2026-11-01 08:00:00"
    assert batch.records[0].hour_start.hour == 8


# ---------------------------------------------------------------------------
# Billing engine with hand-computed values
# ---------------------------------------------------------------------------

def test_billing_formula_hand_computed(app, tmp_path):
    month = "2026-01"  # 31 days -> 744 hours
    keys = month_hour_keys(month)
    assert len(keys) == expected_hours_for_month(month) == 744

    csv_path = tmp_path / "hand.csv"
    rows = [(m, k, "1000") for m in ("TA", "TB") for k in keys]
    write_csv(csv_path, rows)

    client = app.test_client()
    with csv_path.open("rb") as fh:
        resp = client.post(
            "/import",
            data={"month": month, "file": (fh, "hand.csv")},
            content_type="multipart/form-data",
        )
    assert resp.status_code == 302

    old = Scheme(
        "old", tuple(Decimal("1.0") for _ in range(24)),
        Decimal("100"), Decimal("0.5"),
    )
    new = Scheme(
        "new", tuple(Decimal("2.0") for _ in range(24)),
        Decimal("700"), Decimal("1"),
    )

    with app.app_context():
        from app.db import get_db

        result = compute_trial(get_db(), month, old, new)

    assert result.complete_count == 2
    for meter in result.meters:
        assert meter.total_kwh == Decimal("744")  # 744 h * 1000 Wh
        assert meter.old_cost == Decimal("1066.0")
        # 744*1.0 hourly + max(0,744-100)*0.5 = 744 + 322
        assert meter.new_cost == Decimal("1532.0")
        # 744*2.0 + max(0,744-700)*1 = 1488 + 44
        assert meter.delta == Decimal("466.0")
    assert result.old_total == Decimal("2132.0")
    assert result.new_total == Decimal("3064.0")
    assert result.up_count == 2


def test_trial_post_html_and_json_and_persistence(client, app, tmp_path):
    month = "2026-02"  # 28 days -> 672 hours
    keys = month_hour_keys(month)
    csv_path = tmp_path / "feb_full.csv"
    rows = [("FULL", k, "1000") for k in keys]
    rows += [("PART", keys[0], "500"), ("PART", keys[1], "500")]
    write_csv(csv_path, rows)
    with csv_path.open("rb") as fh:
        resp = client.post(
            "/import",
            data={"month": month, "file": (fh, "feb.csv")},
            content_type="multipart/form-data",
        )
    assert resp.status_code == 302

    form = {"month": month}
    for h in range(24):
        form[f"old_p{h}"] = "0.6"
        form[f"new_p{h}"] = "0.8"
    form["old_threshold"] = "500"
    form["old_surcharge"] = "0.1"
    form["new_threshold"] = "500"
    form["new_surcharge"] = "0.2"

    resp = client.post("/trial", data=form)
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "试算完成" in text
    assert "PART" in text and "漏报 670 小时" in text  # 672 - 2
    assert "不试算" in text
    # FULL: 672 kWh; old = 672*0.6 + (672-500)*0.1 = 403.2+17.2 = 420.40
    # new = 672*0.8 + 172*0.2 = 537.6+34.4 = 572.00; delta = 151.60
    assert "420.40" in text and "572.00" in text and "+151.60" in text

    # Schemes were persisted: a fresh GET uses them.
    get_resp = client.get(f"/trial?month={month}")
    assert get_resp.status_code == 200
    get_text = get_resp.get_data(as_text=True)
    import re as _re

    assert _re.search(r'name="old_p0"[^>]*value="0\.6"', get_text)
    assert _re.search(r'name="new_p0"[^>]*value="0\.8"', get_text)
    assert _re.search(r'name="old_threshold"[^>]*value="500"', get_text)
    assert _re.search(r'name="new_surcharge"[^>]*value="0\.2"', get_text)

    # Invalid scheme values -> 400 with field errors, no crash.
    bad = dict(form)
    bad["old_p7"] = "-1"
    bad["new_threshold"] = "not-a-number"
    bad_resp = client.post("/trial", data=bad)
    assert bad_resp.status_code == 400
    assert "不能为负数" in bad_resp.get_data(as_text=True)

    # JSON API reflects the same snapshot and missing handling.
    api = client.post(
        "/api/trial",
        json={
            "month": month,
            "old": {"prices": ["0.6"] * 24, "threshold_kwh": "500", "surcharge": "0.1"},
            "new": {"prices": ["0.8"] * 24, "threshold_kwh": "500", "surcharge": "0.2"},
        },
    )
    assert api.status_code == 200
    data = api.get_json()
    part = next(m for m in data["meters"] if m["meter_id"] == "PART")
    assert part["status"] == "missing" and part["missing_hours"] == 670
    assert part["old_cost"] is None and part["delta"] is None
    full = next(m for m in data["meters"] if m["meter_id"] == "FULL")
    assert full["old_cost"] == "420.4" and full["new_cost"] == "572.0"


def test_price_change_does_not_touch_readings(client, app):
    assert upload_file(client, MAIN_SAMPLE, month="2026-11").status_code == 302
    with app.app_context():
        from app.db import get_db

        count_before = get_db().execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]

    payload_a = {
        "month": "2026-11",
        "old": {"prices": ["0.5"] * 24, "threshold_kwh": "1", "surcharge": "0"},
        "new": {"prices": ["1.5"] * 24, "threshold_kwh": "1", "surcharge": "0"},
    }
    ra = client.post("/api/trial", json=payload_a).get_json()
    payload_b = {
        "month": "2026-11",
        "old": {"prices": ["0.2"] * 24, "threshold_kwh": "99999", "surcharge": "0.9"},
        "new": {"prices": ["0.9"] * 24, "threshold_kwh": "10", "surcharge": "0.3"},
    }
    rb = client.post("/api/trial", json=payload_b).get_json()

    assert ra["reading_rows"] == rb["reading_rows"] == 5016
    assert [m["meter_id"] for m in ra["meters"]] == [m["meter_id"] for m in rb["meters"]]
    # Prices actually changed the numbers.
    assert ra["summary"]["new_total"] != rb["summary"]["new_total"]

    with app.app_context():
        from app.db import get_db

        count_after = get_db().execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
    assert count_before == count_after == 5016


def test_export_csv_matches_result(client):
    assert upload_file(client, MAIN_SAMPLE, month="2026-11").status_code == 302
    resp = client.get("/trial/export?month=2026-11")
    assert resp.status_code == 200
    assert resp.mimetype.startswith("text/csv")
    text = resp.get_data(as_text=True)
    assert "表号,状态,应报小时数" in text
    assert "M007" in text and "缺报" in text
    assert "完整" in text
