"""Tariff schemes and the trial calculation engine.

Billing rule (per meter, per natural month, Beijing hour starts):

    hourly_fee   = sum_h (Wh_h / 1000) * price[hour_of_day(h)]
    excess_kwh   = max(0, total_kwh - monthly_threshold_kwh)
    surcharge    = excess_kwh * excess_surcharge_unit_price
    total_fee    = hourly_fee + surcharge

A meter is "complete" only when every expected hour of the natural month
(24 * days_in_month slots) has an effective reading.  Incomplete meters are
reported with their missing-hour count and are NOT priced.  Both the old and
new fees (and the missing status) are derived from one grouped snapshot of the
readings table in a single call, so changing prices can never mix reading
versions.

Consistency rules for the HTTP layer:

* A ``save: true`` API request persists ONLY the roles explicitly present in
  the request (``old`` and/or ``new``).  Each role is an independent row, so
  two operators saving different roles can never rewrite each other's scheme
  from a stale read-modify-write pair.  All roles of one request are upserted
  in a single transaction; a write failure rolls the whole request back and
  the previously effective schemes stay in place.
* Every trial (page GET, HTML POST, export, JSON API with or without save)
  loads the effective schemes AND the month's readings inside ONE read
  transaction, so unspecified prices and readings always come from the same
  committed snapshot.  SQLite WAL lets CSV imports commit while that snapshot
  is open, so supplementary readings are never blocked.
"""
from __future__ import annotations

import calendar
import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping

from .config import (
    DEFAULT_NEW_PRICES,
    DEFAULT_NEW_SURCHARGE,
    DEFAULT_NEW_THRESHOLD,
    DEFAULT_OLD_PRICES,
    DEFAULT_OLD_SURCHARGE,
    DEFAULT_OLD_THRESHOLD,
)

HOURS_PER_DAY = 24
WH_PER_KWH = Decimal(1000)
MONEY_QUANT = Decimal("0.01")
_DECIMAL_RE = re.compile(r"^[+-]?\d+(\.\d+)?$")


class SchemeError(ValueError):
    """One or more scheme fields are invalid."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


@dataclass(frozen=True)
class Scheme:
    role: str                       # 'old' | 'new'
    prices: tuple[Decimal, ...]      # 24 prices, index = hour start (0..23)
    threshold_kwh: Decimal
    surcharge: Decimal

    def price_strings(self) -> list[str]:
        return [format(p, "f") for p in self.prices]

    def to_json(self) -> str:
        return json.dumps(self.price_strings(), ensure_ascii=False)


def _parse_nonneg_decimal(raw: Any, label: str, errors: list[str]) -> Decimal | None:
    if raw is None:
        errors.append(f"{label}不能为空")
        return None
    text = str(raw).strip()
    if not text:
        errors.append(f"{label}不能为空")
        return None
    if not _DECIMAL_RE.match(text):
        errors.append(f"{label}必须是数字，实际为：{text!r}")
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        errors.append(f"{label}不是合法数字：{text!r}")
        return None
    if not value.is_finite():
        errors.append(f"{label}必须是有限数字")
        return None
    if value < 0:
        errors.append(f"{label}不能为负数")
        return None
    if value > Decimal("1000000"):
        errors.append(f"{label}数值过大（上限 1000000）")
        return None
    return value


def scheme_from_form(form: Mapping[str, Any], role: str) -> Scheme:
    """Parse and validate the 24 hourly prices + threshold + surcharge."""
    errors: list[str] = []
    prices: list[Decimal] = []
    for hour in range(HOURS_PER_DAY):
        value = _parse_nonneg_decimal(
            form.get(f"{role}_p{hour}"), f"{role} 方案 {hour:02d} 时单价", errors
        )
        if value is not None:
            prices.append(value)
    threshold = _parse_nonneg_decimal(
        form.get(f"{role}_threshold"), f"{'旧' if role == 'old' else '新'}方案月门槛", errors
    )
    surcharge = _parse_nonneg_decimal(
        form.get(f"{role}_surcharge"), f"{'旧' if role == 'old' else '新'}方案超额附加单价", errors
    )
    if errors:
        raise SchemeError(errors)
    assert threshold is not None and surcharge is not None and len(prices) == 24
    return Scheme(
        role=role,
        prices=tuple(prices),
        threshold_kwh=threshold,
        surcharge=surcharge,
    )


def default_scheme(role: str) -> Scheme:
    if role == "old":
        prices = DEFAULT_OLD_PRICES
        threshold = DEFAULT_OLD_THRESHOLD
        surcharge = DEFAULT_OLD_SURCHARGE
    else:
        prices = DEFAULT_NEW_PRICES
        threshold = DEFAULT_NEW_THRESHOLD
        surcharge = DEFAULT_NEW_SURCHARGE
    return Scheme(
        role=role,
        prices=tuple(Decimal(p) for p in prices),
        threshold_kwh=Decimal(threshold),
        surcharge=Decimal(surcharge),
    )


def scheme_from_row(row: sqlite3.Row) -> Scheme:
    try:
        raw_prices = json.loads(row["prices_json"])
        prices = tuple(Decimal(str(p)) for p in raw_prices)
        if len(prices) != 24:
            raise ValueError("price count != 24")
        return Scheme(
            role=row["role"],
            prices=prices,
            threshold_kwh=Decimal(row["threshold_kwh"]),
            surcharge=Decimal(row["surcharge"]),
        )
    except Exception as exc:  # corrupted config -> fall back to defaults
        raise SchemeError([f"已保存的{row['role']}方案配置损坏：{exc}"]) from exc


def load_schemes(conn: sqlite3.Connection) -> tuple[Scheme, Scheme, bool]:
    """Return (old, new, used_saved). Missing/corrupt rows use defaults."""
    rows = {r["role"]: r for r in conn.execute("SELECT * FROM schemes")}
    used_saved = "old" in rows and "new" in rows
    old = scheme_from_row(rows["old"]) if "old" in rows else default_scheme("old")
    new = scheme_from_row(rows["new"]) if "new" in rows else default_scheme("new")
    return old, new, used_saved


SCHEME_UPSERT_SQL = """
    INSERT INTO schemes (role, prices_json, threshold_kwh, surcharge, updated_at)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(role) DO UPDATE SET
        prices_json = excluded.prices_json,
        threshold_kwh = excluded.threshold_kwh,
        surcharge = excluded.surcharge,
        updated_at = excluded.updated_at
"""


def _upsert_scheme(conn: sqlite3.Connection, scheme: Scheme, now_text: str) -> None:
    conn.execute(
        SCHEME_UPSERT_SQL,
        (
            scheme.role,
            scheme.to_json(),
            format(scheme.threshold_kwh, "f"),
            format(scheme.surcharge, "f"),
            now_text,
        ),
    )


def save_roles(
    conn: sqlite3.Connection,
    schemes: Iterable[Scheme],
    now_text: str,
) -> list[str]:
    """Persist exactly the supplied schemes (one per role) atomically.

    Only roles present in ``schemes`` are written.  In particular a partial
    API save (e.g. ``{"save": true, "old": ...}``) never rewrites the ``new``
    row with a value loaded before a concurrent save.  All upserts share one
    transaction: any failure rolls back every write of this request, leaving
    the previously effective schemes untouched.  Returns the saved roles.
    """
    scheme_list = list(schemes)
    roles = [scheme.role for scheme in scheme_list]
    with conn:
        for scheme in scheme_list:
            _upsert_scheme(conn, scheme, now_text)
    return roles


def save_schemes(
    conn: sqlite3.Connection, old: Scheme, new: Scheme, now_text: str
) -> None:
    """Persist both roles together (the HTML form always submits both)."""
    save_roles(conn, (old, new), now_text)


# ---------------------------------------------------------------------------
# Calculation
# ---------------------------------------------------------------------------

@dataclass
class MeterResult:
    meter_id: str
    status: str                  # 'complete' | 'missing'
    reported_hours: int
    expected_hours: int
    missing_hours: int
    total_kwh: Decimal | None = None
    old_base: Decimal | None = None
    old_surcharge_fee: Decimal | None = None
    old_cost: Decimal | None = None
    new_base: Decimal | None = None
    new_surcharge_fee: Decimal | None = None
    new_cost: Decimal | None = None
    delta: Decimal | None = None     # new - old


@dataclass
class TrialResult:
    month: str
    expected_hours: int
    meters: list[MeterResult] = field(default_factory=list)
    old_total: Decimal = Decimal(0)
    new_total: Decimal = Decimal(0)
    delta_total: Decimal = Decimal(0)
    complete_count: int = 0
    missing_count: int = 0
    up_count: int = 0
    down_count: int = 0
    flat_count: int = 0
    reading_rows: int = 0


def expected_hours_for_month(month: str) -> int:
    year, mon = (int(x) for x in month.split("-"))
    return calendar.monthrange(year, mon)[1] * HOURS_PER_DAY


def load_month_rows(conn: sqlite3.Connection, month: str) -> dict[str, list[tuple[str, int]]]:
    """One read-only snapshot of all effective readings for the month."""
    rows = conn.execute(
        """
        SELECT meter_id, hour_start, wh
          FROM readings
         WHERE month = ?
         ORDER BY meter_id ASC, hour_start ASC
        """,
        (month,),
    ).fetchall()
    grouped: dict[str, list[tuple[str, int]]] = {}
    for row in rows:
        grouped.setdefault(row["meter_id"], []).append((row["hour_start"], row["wh"]))
    return grouped


@contextmanager
def read_snapshot(conn: sqlite3.Connection):
    """Pin one SQLite read snapshot across several queries.

    A plain SELECT is its own statement snapshot; reading the schemes table
    and the readings table in separate statements could therefore observe
    different committed states under concurrent saves/imports.  One explicit
    read transaction makes every read see the same committed point in time.
    In WAL mode this snapshot does not block writers, so CSV supplements can
    still be committed while a trial is being prepared.
    """
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def load_trial_snapshot(
    conn: sqlite3.Connection, month: str
) -> tuple[Scheme, Scheme, bool, dict[str, list[tuple[str, int]]]]:
    """Load effective (old, new) schemes and the month's readings as one snapshot."""
    with read_snapshot(conn):
        old_scheme, new_scheme, used_saved = load_schemes(conn)
        grouped = load_month_rows(conn, month)
    return old_scheme, new_scheme, used_saved, grouped


def price_hour_of(hour_start: str) -> int:
    # Stored format is 'YYYY-MM-DD HH:MM:SS' (Beijing wall time).
    return int(hour_start[11:13])


def meter_fee(rows: list[tuple[str, int]], scheme: Scheme) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Return (hourly_base, surcharge_fee, total_fee, total_kwh)."""
    base = Decimal(0)
    total_wh = 0
    for hour_start, wh in rows:
        kwh = Decimal(wh) / WH_PER_KWH
        base += kwh * scheme.prices[price_hour_of(hour_start)]
        total_wh += wh
    total_kwh = Decimal(total_wh) / WH_PER_KWH
    excess_kwh = max(Decimal(0), total_kwh - scheme.threshold_kwh)
    surcharge_fee = excess_kwh * scheme.surcharge
    return base, surcharge_fee, base + surcharge_fee, total_kwh


def compute_trial(
    conn: sqlite3.Connection,
    month: str,
    old_scheme: Scheme,
    new_scheme: Scheme,
    grouped: dict[str, list[tuple[str, int]]] | None = None,
) -> TrialResult:
    """Compute old + new fees and missing status from one readings snapshot.

    ``grouped`` may be a readings grouping already loaded from a shared
    ``load_trial_snapshot`` transaction; when omitted the month's readings are
    loaded in a single query (still one consistent statement snapshot).
    """
    expected = expected_hours_for_month(month)
    if grouped is None:
        grouped = load_month_rows(conn, month)

    result = TrialResult(month=month, expected_hours=expected)
    result.reading_rows = sum(len(v) for v in grouped.values())

    for meter_id in sorted(grouped.keys()):
        rows = grouped[meter_id]
        reported = len(rows)  # PK (meter_id, hour_start) guarantees one row/hour
        missing = expected - reported
        meter = MeterResult(
            meter_id=meter_id,
            status="complete" if missing <= 0 else "missing",
            reported_hours=reported,
            expected_hours=expected,
            missing_hours=max(missing, 0),
        )
        if missing > 0:
            result.missing_count += 1
        else:
            # Both schemes are evaluated against the exact same `rows`.
            old_base, old_extra, old_fee, total_kwh = meter_fee(rows, old_scheme)
            new_base, new_extra, new_fee, _ = meter_fee(rows, new_scheme)
            delta = new_fee - old_fee
            meter.total_kwh = total_kwh
            meter.old_base = old_base
            meter.old_surcharge_fee = old_extra
            meter.old_cost = old_fee
            meter.new_base = new_base
            meter.new_surcharge_fee = new_extra
            meter.new_cost = new_fee
            meter.delta = delta
            result.complete_count += 1
            result.old_total += old_fee
            result.new_total += new_fee
            result.delta_total += delta
            if delta > MONEY_QUANT / 2:
                result.up_count += 1
            elif delta < -(MONEY_QUANT / 2):
                result.down_count += 1
            else:
                result.flat_count += 1
        result.meters.append(meter)
    return result


def month_overview(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Summary rows for the home page."""
    rows = conn.execute(
        """
        SELECT month,
               COUNT(DISTINCT meter_id) AS meter_count,
               COUNT(*)                 AS reading_count,
               MAX(updated_at)          AS last_update
          FROM readings
         GROUP BY month
         ORDER BY month DESC
        """
    ).fetchall()
    overview: list[dict[str, Any]] = []
    for row in rows:
        month = row["month"]
        expected = expected_hours_for_month(month)
        grouped = load_month_rows(conn, month)
        complete = sum(1 for vals in grouped.values() if len(vals) >= expected)
        overview.append(
            {
                "month": month,
                "meter_count": row["meter_count"],
                "reading_count": row["reading_count"],
                "expected_hours": expected,
                "complete_meter_count": complete,
                "missing_meter_count": len(grouped) - complete,
                "last_update": row["last_update"],
            }
        )
    return overview


def money(value: Decimal | None) -> str:
    if value is None:
        return "—"
    quantized = value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    return f"{quantized:,.2f}"


def kwh_text(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return f"{value:,.2f}"


def delta_text(value: Decimal | None) -> str:
    if value is None:
        return "—"
    q = value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    sign = "+" if q > 0 else ""
    return f"{sign}{q:,.2f}"
