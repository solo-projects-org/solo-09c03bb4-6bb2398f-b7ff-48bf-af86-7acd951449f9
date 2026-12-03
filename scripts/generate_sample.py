#!/usr/bin/env python3
"""Generate the uploadable sample CSVs for 2026-11 (a 30-day natural month).

Outputs (into ../samples):
  sample_readings_2026-11.csv  main sample: M001..M006 complete (720 h each),
                               M007 missing all 24 hours of 2026-11-15
  supplement_2026-11.csv       the 24 missing M007 rows (a 补报 upload)
  correction_2026-11.csv       three corrected M001 rows (a 更正 upload)
  invalid_example.csv          contains one negative Wh row -> whole batch
                               must be rejected

All values are deterministic (fixed seeds) non-negative integer Wh.

Meter mapping (for the README / demo narrative):
  M001 综合办公楼   daytime office load, target ~4200 kWh
  M002 学生宿舍     evening/night dorm load, target ~2600 kWh
  M003 生产车间     heavy daytime workshop, target ~8600 kWh
  M004 数据机房     flat 24x7 load, target ~3200 kWh
  M005 食堂         meal peaks at noon/evening, target ~1800 kWh
  M006 冷链仓库     night-heavy refrigeration, target ~2400 kWh
  M007 维修间       daytime load, with 2026-11-15 missing in the main sample
"""
from __future__ import annotations

import csv
import random
from datetime import date, datetime, timedelta
from pathlib import Path

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "samples"
YEAR, MONTH = 2026, 11
DAYS = 30

# 24 baseline Wh-per-hour profiles (hour start 00 .. 23), before scaling.
PROFILES: dict[str, list[float]] = {
    "M001": [
        90, 80, 70, 70, 80, 100, 160, 320, 650, 1150, 1250, 1050,
        720, 820, 1180, 1250, 1100, 760, 420, 260, 180, 150, 120, 100,
    ],
    "M002": [
        260, 240, 220, 200, 180, 170, 180, 220, 260, 240, 210, 200,
        220, 230, 240, 260, 300, 380, 520, 680, 760, 720, 560, 400,
    ],
    "M003": [
        300, 280, 260, 260, 300, 420, 700, 1200, 1800, 2100, 2200, 2150,
        1600, 1900, 2200, 2250, 2100, 1800, 1400, 900, 600, 480, 400, 340,
    ],
    "M004": [
        430, 420, 415, 410, 410, 420, 430, 440, 450, 455, 460, 455,
        450, 448, 452, 460, 465, 460, 450, 445, 440, 435, 430, 425,
    ],
    "M005": [
        60, 50, 45, 40, 45, 80, 160, 300, 520, 700, 980, 1150,
        900, 520, 300, 260, 340, 620, 1050, 1250, 980, 620, 300, 140,
    ],
    "M006": [
        # 冷链仓库：制冷压缩机主要在深夜谷段运行，白天负荷低
        760, 780, 800, 800, 780, 740, 680, 560,
        400, 320, 260, 240, 240, 260, 300, 340,
        380, 420, 460, 500, 520, 540, 600, 680,
    ],
    "M007": [
        70, 60, 55, 55, 60, 90, 150, 260, 480, 820, 900, 820,
        600, 680, 860, 920, 800, 560, 320, 200, 140, 120, 100, 80,
    ],
}

# Target monthly energy in kWh and weekend load factor.
TARGET_KWH = {
    "M001": 4200,
    "M002": 2600,
    "M003": 8600,
    "M004": 3200,
    "M005": 1800,
    "M006": 2400,
    "M007": 2100,
}
WEEKEND_FACTOR = {
    "M001": 0.22,
    "M002": 0.80,
    "M003": 0.45,
    "M004": 1.00,
    "M005": 0.70,
    "M006": 0.90,
    "M007": 0.30,
}
MISSING_DAY = date(YEAR, MONTH, 15)  # M007 has no rows for this day in main file


def month_days() -> list[date]:
    return [date(YEAR, MONTH, d) for d in range(1, DAYS + 1)]


def build_meter_rows(meter_id: str) -> dict[str, int]:
    """Return {hour_key: wh} for every hour of the month for one meter."""
    profile = PROFILES[meter_id]
    days = month_days()
    base_month_wh = sum(
        sum(profile) * (WEEKEND_FACTOR[meter_id] if d.weekday() >= 5 else 1.0)
        for d in days
    )
    scale = TARGET_KWH[meter_id] * 1000.0 / base_month_wh
    rng = random.Random(20261101 + int(meter_id[1:]))

    rows: dict[str, int] = {}
    for d in days:
        day_factor = WEEKEND_FACTOR[meter_id] if d.weekday() >= 5 else 1.0
        for hour in range(24):
            ts = datetime(d.year, d.month, d.day, hour, 0, 0)
            noise = rng.uniform(0.94, 1.06)
            wh = int(round(profile[hour] * scale * day_factor * noise))
            if wh < 0:
                wh = 0
            rows[ts.strftime("%Y-%m-%d %H:%M:%S")] = wh
    return rows


def write_csv(path: Path, header: list[str], rows: list[tuple[str, str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


def main() -> None:
    SAMPLE_DIR.mkdir(parents=True, exist_ok=True)
    header = ["表号", "时间", "电量(Wh)"]
    all_rows: dict[str, dict[str, int]] = {m: build_meter_rows(m) for m in PROFILES}

    # ---- main sample ----
    main_rows: list[tuple[str, str, str]] = []
    totals: dict[str, int] = {}
    for meter_id, hours in all_rows.items():
        total = 0
        for hour_key, wh in sorted(hours.items()):
            ts_date = datetime.strptime(hour_key, "%Y-%m-%d %H:%M:%S").date()
            if meter_id == "M007" and ts_date == MISSING_DAY:
                continue  # missing report: omitted from the main sample
            main_rows.append((meter_id, hour_key, str(wh)))
            total += wh
        totals[meter_id] = total
    main_path = SAMPLE_DIR / "sample_readings_2026-11.csv"
    write_csv(main_path, header, main_rows)

    # ---- supplement: the 24 omitted M007 hours ----
    supp_rows = [
        ("M007", k, str(v))
        for k, v in sorted(all_rows["M007"].items())
        if datetime.strptime(k, "%Y-%m-%d %H:%M:%S").date() == MISSING_DAY
    ]
    supp_path = SAMPLE_DIR / "supplement_2026-11.csv"
    write_csv(supp_path, header, supp_rows)

    # ---- correction: three existing M001 keys with corrected values ----
    corr = [
        ("M001", f"{YEAR}-{MONTH:02d}-03 09:00:00", "1500"),
        ("M001", f"{YEAR}-{MONTH:02d}-10 14:00:00", "1600"),
        ("M001", f"{YEAR}-{MONTH:02d}-20 19:00:00", "900"),
    ]
    corr_path = SAMPLE_DIR / "correction_2026-11.csv"
    write_csv(corr_path, header, corr)

    # ---- invalid example: valid-looking rows plus one negative Wh row ----
    invalid_rows = [
        ("M901", f"{YEAR}-{MONTH:02d}-01 00:00:00", "120"),
        ("M901", f"{YEAR}-{MONTH:02d}-01 01:00:00", "135"),
        ("M902", f"{YEAR}-{MONTH:02d}-01 00:00:00", "210"),
        ("M902", f"{YEAR}-{MONTH:02d}-01 01:00:00", "-50"),   # invalid: negative
        ("M902", f"{YEAR}-{MONTH:02d}-01 02:00:00", "240"),
    ]
    invalid_path = SAMPLE_DIR / "invalid_example.csv"
    write_csv(invalid_path, header, invalid_rows)

    print(f"wrote {main_path} ({len(main_rows)} data rows)")
    for meter_id in sorted(totals):
        print(f"  {meter_id}: {totals[meter_id]/1000:8.2f} kWh in main sample")
    print(f"wrote {supp_path} ({len(supp_rows)} supplement rows)")
    print(f"wrote {corr_path} ({len(corr)} correction rows)")
    print(f"wrote {invalid_path} ({len(invalid_rows)} rows, one invalid)")


if __name__ == "__main__":
    main()
