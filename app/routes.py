"""HTTP routes: import, trial calculation, sample download, JSON API."""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime

from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

from .config import (
    DEFAULT_NEW_PRICES,
    DEFAULT_NEW_SURCHARGE,
    DEFAULT_NEW_THRESHOLD,
    DEFAULT_OLD_PRICES,
    DEFAULT_OLD_SURCHARGE,
    DEFAULT_OLD_THRESHOLD,
    MONTH_RE,
    SAMPLE_DIR,
    BEIJING_TZ,
)
from .db import get_db
from .importing import (
    CSVFormatError,
    ParsedBatch,
    commit_batch,
    parse_csv,
    record_rejected,
)
from .pricing import (
    SchemeError,
    compute_trial,
    load_schemes,
    month_overview,
    scheme_from_form,
    save_schemes,
)

bp = Blueprint("main", __name__)

SAMPLE_FILES = {
    "sample_readings_2026-11.csv",
    "correction_2026-11.csv",
    "supplement_2026-11.csv",
    "invalid_example.csv",
}


def now_beijing_text() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


EXAMPLE_SCHEME_CONTEXT = {
    "example_old_prices": DEFAULT_OLD_PRICES,
    "example_new_prices": DEFAULT_NEW_PRICES,
    "example_old_threshold": DEFAULT_OLD_THRESHOLD,
    "example_old_surcharge": DEFAULT_OLD_SURCHARGE,
    "example_new_threshold": DEFAULT_NEW_THRESHOLD,
    "example_new_surcharge": DEFAULT_NEW_SURCHARGE,
}


def valid_month(value: str | None) -> bool:
    import re

    return bool(value and re.match(MONTH_RE, value))


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@bp.get("/healthz")
def healthz():
    return jsonify(status="ok")


@bp.get("/")
def index():
    conn = get_db()
    months = month_overview(conn)
    batches = conn.execute(
        "SELECT * FROM import_batches ORDER BY id DESC LIMIT 12"
    ).fetchall()
    return render_template(
        "index.html",
        months=months,
        batches=batches,
        import_failed=None,
        form_month="",
    )


def _process_upload(upload, month_raw: str | None) -> tuple[int, dict]:
    """Shared import logic for the HTML form and the JSON API."""
    filename = (getattr(upload, "filename", None) or "upload.csv").split("/")[-1]
    month = (month_raw or "").strip() or None
    if month is not None and not valid_month(month):
        return 400, {"format_error": f"月份格式应为 YYYY-MM，收到：{month_raw!r}"}

    try:
        batch: ParsedBatch = parse_csv(upload.stream, filename=filename, selected_month=month)
    except CSVFormatError as exc:
        conn = get_db()
        record_rejected(conn, filename, month, None, str(exc), now_beijing_text())
        current_app.logger.warning("CSV import rejected (format): %s", exc)
        return 400, {"format_error": str(exc)}

    conn = get_db()
    now_text = now_beijing_text()
    if not batch.ok:
        record_rejected(conn, filename, batch.month or month, batch, None, now_text)
        current_app.logger.warning(
            "CSV import rejected (%d row errors) for %s", len(batch.errors), filename
        )
        return 400, {"batch": batch}

    stats = commit_batch(conn, batch, now_text)
    current_app.logger.info(
        "CSV imported %s: rows=%d inserted=%d updated=%d unchanged=%d",
        filename, stats.row_count, stats.inserted, stats.updated, stats.unchanged,
    )
    return 200, {"stats": stats, "batch_month": stats.month}


@bp.post("/import")
def import_upload():
    upload = request.files.get("file")
    month_raw = request.form.get("month", "")
    if upload is None or not upload.filename:
        flash("请先选择要导入的 CSV 文件。", "danger")
        return redirect(url_for("main.index") + "#import")

    status, payload = _process_upload(upload, month_raw)
    if status == 200:
        stats = payload["stats"]
        flash(
            f"导入成功（{stats.month}）：共 {stats.row_count} 行；"
            f"新增 {stats.inserted} 条，更正 {stats.updated} 条，"
            f"内容无变化 {stats.unchanged} 条。",
            "success",
        )
        return redirect(url_for("main.trial", month=stats.month))

    conn = get_db()
    months = month_overview(conn)
    batches = conn.execute(
        "SELECT * FROM import_batches ORDER BY id DESC LIMIT 12"
    ).fetchall()
    if "format_error" in payload:
        flash("整批已退回：文件无法解析，现有读数未发生任何变化。", "danger")
    else:
        flash(
            f"整批已退回：发现 {len(payload['batch'].errors)} 处无效行，"
            "现有读数未发生任何变化。",
            "danger",
        )
    return render_template(
        "index.html",
        months=months,
        batches=batches,
        import_failed=payload,
        form_month=month_raw or "",
    ), 400


@bp.get("/trial")
def trial():
    conn = get_db()
    months = [item["month"] for item in month_overview(conn)]
    month = request.args.get("month", "").strip()
    if not month:
        month = months[0] if months else ""
    elif not valid_month(month):
        flash(f"月份参数无效：{month}", "danger")
        month = months[0] if months else ""

    old_scheme, new_scheme, used_saved = load_schemes(conn)
    result = compute_trial(conn, month, old_scheme, new_scheme) if month else None

    return render_template(
        "trial.html",
        month=month,
        months=months,
        old_scheme=old_scheme,
        new_scheme=new_scheme,
        old_prices=old_scheme.price_strings(),
        new_prices=new_scheme.price_strings(),
        result=result,
        used_saved=used_saved,
        form_errors=None,
        raw_form=None,
        **EXAMPLE_SCHEME_CONTEXT,
    )


@bp.post("/trial")
def trial_calc():
    month = request.form.get("month", "").strip()
    if not valid_month(month):
        flash("请选择要试算的自然月（YYYY-MM）。", "danger")
        return redirect(url_for("main.index"))

    try:
        old_scheme = scheme_from_form(request.form, "old")
        new_scheme = scheme_from_form(request.form, "new")
    except SchemeError as exc:
        conn = get_db()
        months = [item["month"] for item in month_overview(conn)]
        saved_old, saved_new, _ = load_schemes(conn)
        current_app.logger.warning("Scheme validation failed: %s", exc.errors)
        return render_template(
            "trial.html",
            month=month,
            months=months,
            old_scheme=saved_old,
            new_scheme=saved_new,
            old_prices=saved_old.price_strings(),
            new_prices=saved_new.price_strings(),
            result=None,
            used_saved=True,
            form_errors=exc.errors,
            raw_form=request.form,
            **EXAMPLE_SCHEME_CONTEXT,
        ), 400

    conn = get_db()
    save_schemes(conn, old_scheme, new_scheme, now_beijing_text())
    result = compute_trial(conn, month, old_scheme, new_scheme)
    flash("试算完成：新旧方案已保存，两套费用与缺报状态均基于同一份生效读数。", "success")
    return render_template(
        "trial.html",
        month=month,
        months=[item["month"] for item in month_overview(conn)],
        old_scheme=old_scheme,
        new_scheme=new_scheme,
        old_prices=old_scheme.price_strings(),
        new_prices=new_scheme.price_strings(),
        result=result,
        used_saved=True,
        form_errors=None,
        raw_form=None,
        **EXAMPLE_SCHEME_CONTEXT,
    )


@bp.get("/trial/export")
def trial_export():
    month = request.args.get("month", "").strip()
    if not valid_month(month):
        return "invalid month", 400
    conn = get_db()
    old_scheme, new_scheme, _ = load_schemes(conn)
    result = compute_trial(conn, month, old_scheme, new_scheme)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "表号", "状态", "应报小时数", "实报小时数", "漏报小时数",
            "月用电量(kWh)", "旧方案费用(元)", "新方案费用(元)", "差额新-旧(元)",
        ]
    )
    for meter in result.meters:
        writer.writerow(
            [
                meter.meter_id,
                "缺报" if meter.status == "missing" else "完整",
                meter.expected_hours,
                meter.reported_hours,
                meter.missing_hours,
                f"{meter.total_kwh:.6f}" if meter.total_kwh is not None else "",
                f"{meter.old_cost:.4f}" if meter.old_cost is not None else "",
                f"{meter.new_cost:.4f}" if meter.new_cost is not None else "",
                f"{meter.delta:.4f}" if meter.delta is not None else "",
            ]
        )
    # UTF-8 BOM so Excel opens Chinese headers correctly.
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="trial_{month}.csv"'
        },
    )


@bp.get("/samples/<path:filename>")
def sample_file(filename: str):
    if filename not in SAMPLE_FILES:
        return jsonify(error="sample not found"), 404
    return send_from_directory(SAMPLE_DIR, filename, as_attachment=True)


# ---------------------------------------------------------------------------
# JSON API (same engine, convenient for scripting / checks)
# ---------------------------------------------------------------------------

def _scheme_from_payload(role: str, payload: dict) -> "object":
    prices = payload.get("prices")
    if not isinstance(prices, list) or len(prices) != 24:
        raise SchemeError([f"{role} 方案需要恰好 24 个小时单价"])
    form_like = {f"{role}_p{h}": str(p) for h, p in enumerate(prices)}
    form_like[f"{role}_threshold"] = str(payload.get("threshold_kwh", payload.get("threshold", "")))
    form_like[f"{role}_surcharge"] = str(
        payload.get("surcharge", payload.get("excess_surcharge", ""))
    )
    return scheme_from_form(form_like, role)


def _serialize_result(result) -> dict:
    return {
        "month": result.month,
        "expected_hours": result.expected_hours,
        "reading_rows": result.reading_rows,
        "summary": {
            "meter_count": len(result.meters),
            "complete_count": result.complete_count,
            "missing_count": result.missing_count,
            "old_total": str(result.old_total),
            "new_total": str(result.new_total),
            "delta_total": str(result.delta_total),
            "up_count": result.up_count,
            "down_count": result.down_count,
            "flat_count": result.flat_count,
        },
        "meters": [
            {
                "meter_id": m.meter_id,
                "status": m.status,
                "expected_hours": m.expected_hours,
                "reported_hours": m.reported_hours,
                "missing_hours": m.missing_hours,
                "total_kwh": str(m.total_kwh) if m.total_kwh is not None else None,
                "old_cost": str(m.old_cost) if m.old_cost is not None else None,
                "new_cost": str(m.new_cost) if m.new_cost is not None else None,
                "delta": str(m.delta) if m.delta is not None else None,
            }
            for m in result.meters
        ],
    }


@bp.get("/api/months")
def api_months():
    conn = get_db()
    return jsonify(months=month_overview(conn))


@bp.post("/api/import")
def api_import():
    upload = request.files.get("file")
    if upload is None:
        return jsonify(error="缺少上传文件字段 file"), 400
    status, payload = _process_upload(upload, request.form.get("month"))
    if status == 200:
        stats = payload["stats"]
        return jsonify(
            ok=True,
            stats={
                "month": stats.month,
                "row_count": stats.row_count,
                "inserted": stats.inserted,
                "updated": stats.updated,
                "unchanged": stats.unchanged,
                "duplicate_identical": stats.duplicate_identical,
            },
        )
    if "batch" in payload:
        batch = payload["batch"]
        return jsonify(ok=False, errors=[{"line": ln, "message": msg}
                                           for ln, msg in batch.errors]), 400
    return jsonify(ok=False, error=payload["format_error"]), 400


@bp.post("/api/trial")
def api_trial():
    data = request.get_json(silent=True) or {}
    month = str(data.get("month", "")).strip()
    if not valid_month(month):
        return jsonify(error="month 必须为 YYYY-MM"), 400
    conn = get_db()
    saved_old, saved_new, _ = load_schemes(conn)
    try:
        old_scheme = _scheme_from_payload("old", data["old"]) if data.get("old") else saved_old
        new_scheme = _scheme_from_payload("new", data["new"]) if data.get("new") else saved_new
    except SchemeError as exc:
        return jsonify(error="方案参数无效", errors=exc.errors), 400

    if data.get("save"):
        save_schemes(conn, old_scheme, new_scheme, now_beijing_text())
    result = compute_trial(conn, month, old_scheme, new_scheme)
    return jsonify(_serialize_result(result))
