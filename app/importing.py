"""CSV parsing, whole-batch validation and atomic import.

Contract (from the task):
* One file describes one natural month of meter readings.
* Columns: meter number, Beijing-time hour start, non-negative integer Wh.
* Rows are upserted by (meter_id, hour_start): a later file can supplement
  missing hours or correct existing values.
* If ANY row is invalid the whole batch is rejected and the effective
  readings in SQLite remain untouched.
"""
from __future__ import annotations

import csv
import io
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import BinaryIO, Iterable

from .config import BEIJING_TZ, MONTH_RE

# ---------------------------------------------------------------------------
# Header mapping (tolerant of the common Chinese / English spellings)
# ---------------------------------------------------------------------------

_HEADER_ALIASES: dict[str, set[str]] = {
    "meter": {
        "表号", "电表号", "电表编号", "电表", "计量表号", "计量表", "仪表号",
        "meterid", "meter_id", "meter", "meterno", "meter_no", "metercode",
    },
    "time": {
        "时间", "小时起点", "抄表时间", "时刻", "时间戳", "电表时间", "抄表时刻",
        "hourstart", "hour_start", "hour", "datetime", "timestamp", "time",
        "readingtime", "reading_time",
    },
    "wh": {
        "电量", "用电量", "电量wh", "电量(wh)", "电量（wh）", "用电量wh",
        "电量(Wh)", "电量（Wh）", "电量值", "抄表电量", "wh", "energywh",
        "energy_wh", "energywh", "energy", "reading", "读数", "电能",
    },
}

_WH_INTEGER_RE = re.compile(r"^\+?\d+$")
_MONTH_RE = re.compile(MONTH_RE)
_MAX_ERRORS_KEPT = 100


class CSVFormatError(ValueError):
    """The file itself is unusable (missing columns / not CSV / undecodable)."""


@dataclass(frozen=True)
class ReadingRecord:
    meter_id: str
    hour_start: datetime          # naive Beijing wall time, always HH:00:00
    wh: int
    line_no: int
    hour_key: str                 # 'YYYY-MM-DD HH:MM:SS' as stored in SQLite
    month: str                    # 'YYYY-MM'


@dataclass
class ParsedBatch:
    filename: str
    records: list[ReadingRecord] = field(default_factory=list)
    errors: list[tuple[int, str]] = field(default_factory=list)
    month: str | None = None       # resolved month (selected or inferred)
    row_count: int = 0             # non-blank data rows seen
    duplicate_identical: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors and bool(self.records)


def normalize_header(name: str | None) -> str:
    if name is None:
        return ""
    text = name.strip().lower()
    # Drop whitespace and common wrapping punctuation/unit brackets so that
    # e.g. "电量 (Wh)" / "电量（Wh）" both normalise to "电量wh".
    text = re.sub(r"[\s　\[\]()（）:：]", "", text)
    return text


def map_headers(fieldnames: Iterable[str | None]) -> dict[str, str]:
    """Return {role: actual header name}; raise CSVFormatError if incomplete."""
    normalized = {normalize_header(h): h for h in fieldnames if h is not None}
    mapping: dict[str, str] = {}
    for role, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            if alias in normalized:
                mapping[role] = normalized[alias]
                break
    missing = [role for role in ("meter", "time", "wh") if role not in mapping]
    if missing:
        wanted = {
            "meter": "表号 / meter_id",
            "time": "北京时间小时起点 / hour_start",
            "wh": "电量 Wh（非负整数）",
        }
        found = ", ".join(str(h) for h in fieldnames if h)
        raise CSVFormatError(
            "CSV 缺少必需列：" + "、".join(wanted[r] for r in missing)
            + f"。实际表头为：{found or '(空)'}"
        )
    return mapping


def decode_csv_bytes(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CSVFormatError("CSV 编码无法识别，请另存为 UTF-8（带 BOM 亦可）后重试")


def parse_hour_start(value: str, line_no: int) -> datetime:
    text = value.strip()
    if not text:
        raise ValueError("时间为空")
    candidate = text.replace("/", "-")
    dt: datetime | None = None
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d %H",
            "%Y-%m-%d",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M",
        ):
            try:
                dt = datetime.strptime(candidate, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        raise ValueError(f"时间格式无法识别：{text!r}（应为 YYYY-MM-DD HH:00）")
    if dt.tzinfo is not None:
        # An explicit offset is interpreted as an absolute instant and
        # converted to Beijing wall time.
        dt = dt.astimezone(BEIJING_TZ).replace(tzinfo=None)
    if dt.microsecond != 0 or dt.second != 0 or dt.minute != 0:
        raise ValueError("小时起点必须是整点（分、秒均为 0）")
    if not (2000 <= dt.year <= 2100):
        raise ValueError(f"年份超出允许范围 2000-2100：{dt.year}")
    return dt


def parse_wh(value: str) -> int:
    text = value.strip()
    if not _WH_INTEGER_RE.fullmatch(text):
        raise ValueError(f"电量必须是非负整数 Wh，实际为：{value!r}")
    wh = int(text)
    if wh > 10**12:
        raise ValueError("电量数值过大（超过 10^12 Wh）")
    return wh


def parse_csv(
    stream: BinaryIO | bytes,
    filename: str = "upload.csv",
    selected_month: str | None = None,
) -> ParsedBatch:
    """Parse and fully validate a CSV stream. Never touches the database."""
    if isinstance(stream, bytes):
        raw = stream
    else:
        raw = stream.read()
    if not raw.strip():
        raise CSVFormatError("上传的文件为空")
    if selected_month is not None and not _MONTH_RE.match(selected_month):
        raise CSVFormatError(f"月份参数格式应为 YYYY-MM，收到：{selected_month!r}")

    text = decode_csv_bytes(raw)
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise CSVFormatError("CSV 没有表头行")
    mapping = map_headers(reader.fieldnames)

    batch = ParsedBatch(filename=filename)
    seen_keys: dict[tuple[str, str], tuple[int, int]] = {}  # key -> (line_no, wh)
    months: set[str] = set()

    for row in reader:
        line_no = reader.line_num
        batch.row_count += 1
        try:
            meter_id = (row.get(mapping["meter"]) or "").strip()
            if not meter_id:
                raise ValueError("表号为空")
            if len(meter_id) > 64:
                raise ValueError("表号长度不能超过 64 个字符")

            dt = parse_hour_start(row.get(mapping["time"]) or "", line_no)
            wh = parse_wh(row.get(mapping["wh"]) or "")

            month = dt.strftime("%Y-%m")
            if selected_month is not None and month != selected_month:
                raise ValueError(
                    f"该行属于 {month}，与指定导入月份 {selected_month} 不一致"
                )
            months.add(month)

            hour_key = dt.strftime("%Y-%m-%d %H:%M:%S")
            key = (meter_id, hour_key)
            if key in seen_keys:
                prev_line, prev_wh = seen_keys[key]
                if prev_wh == wh:
                    batch.duplicate_identical += 1
                    continue
                raise ValueError(
                    f"同一表号同一时刻在本文件内出现冲突数据（另见第 {prev_line} 行："
                    f"{prev_wh} Wh vs {wh} Wh）"
                )
            seen_keys[key] = (line_no, wh)
            batch.records.append(
                ReadingRecord(
                    meter_id=meter_id,
                    hour_start=dt,
                    wh=wh,
                    line_no=line_no,
                    hour_key=hour_key,
                    month=month,
                )
            )
        except ValueError as exc:
            if len(batch.errors) < _MAX_ERRORS_KEPT:
                batch.errors.append((line_no, str(exc)))

    if not batch.records and not batch.errors:
        raise CSVFormatError("CSV 中没有数据行（只有表头或空行）")

    if selected_month is not None:
        batch.month = selected_month
    elif len(months) == 1:
        batch.month = next(iter(months))
    elif len(months) > 1:
        batch.errors.append(
            (
                0,
                "文件包含多个自然月（"
                + "、".join(sorted(months))
                + "），请在导入时指定月份，或按月份拆分后再导入",
            )
        )
        batch.month = None
    return batch


@dataclass
class ImportStats:
    month: str
    row_count: int
    inserted: int
    updated: int
    unchanged: int
    duplicate_identical: int


def commit_batch(conn: sqlite3.Connection, batch: ParsedBatch, now_text: str) -> ImportStats:
    """Apply a validated batch in one transaction. Caller owns the connection."""
    if not batch.ok or batch.month is None:
        raise ValueError("refusing to commit an invalid or unresolved batch")

    inserted = updated = unchanged = 0
    try:
        with conn:  # transaction; commits on success, rolls back on exception
            for rec in batch.records:
                cur = conn.execute(
                    "SELECT wh FROM readings WHERE meter_id = ? AND hour_start = ?",
                    (rec.meter_id, rec.hour_key),
                )
                existing = cur.fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO readings
                            (meter_id, hour_start, month, wh, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (rec.meter_id, rec.hour_key, rec.month, rec.wh, now_text),
                    )
                    inserted += 1
                elif existing["wh"] != rec.wh:
                    conn.execute(
                        """
                        UPDATE readings
                           SET wh = ?, month = ?, updated_at = ?
                         WHERE meter_id = ? AND hour_start = ?
                        """,
                        (rec.wh, rec.month, now_text, rec.meter_id, rec.hour_key),
                    )
                    updated += 1
                else:
                    unchanged += 1

            conn.execute(
                """
                INSERT INTO import_batches
                    (filename, month, status, row_count, inserted, updated,
                     unchanged, error_summary, created_at)
                VALUES (?, ?, 'success', ?, ?, ?, ?, NULL, ?)
                """,
                (
                    batch.filename,
                    batch.month,
                    batch.row_count,
                    inserted,
                    updated,
                    unchanged,
                    now_text,
                ),
            )
    except Exception:
        # The `with conn` context already rolled back; make the guarantee explicit.
        conn.rollback()
        raise

    return ImportStats(
        month=batch.month,
        row_count=batch.row_count,
        inserted=inserted,
        updated=updated,
        unchanged=unchanged,
        duplicate_identical=batch.duplicate_identical,
    )


def record_rejected(
    conn: sqlite3.Connection,
    filename: str,
    month: str | None,
    batch: ParsedBatch | None,
    format_error: str | None,
    now_text: str,
) -> None:
    """Audit-only record of a rejected attempt (never touches readings)."""
    if format_error is not None:
        summary = format_error
        row_count = 0
    else:
        assert batch is not None
        shown = "; ".join(f"第{ln}行: {msg}" for ln, msg in batch.errors[:20])
        if len(batch.errors) > 20:
            shown += f"；…（共 {len(batch.errors)} 条）"
        summary = shown
        row_count = batch.row_count
    with conn:
        conn.execute(
            """
            INSERT INTO import_batches
                (filename, month, status, row_count, inserted, updated,
                 unchanged, error_summary, created_at)
            VALUES (?, ?, 'rejected', ?, 0, 0, 0, ?, ?)
            """,
            (filename, month, row_count, summary[:2000], now_text),
        )
