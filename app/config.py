"""Global configuration and shared constants.

Beijing time is fixed UTC+8 (China has no daylight saving time), so a fixed
timezone offset is enough and avoids relying on the system tzdata package
inside the slim Docker image.
"""
from __future__ import annotations

import os
from datetime import timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SAMPLE_DIR = BASE_DIR / "samples"
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

BEIJING_TZ = timezone(timedelta(hours=8))

MONTH_RE = r"^\d{4}-(0[1-9]|1[0-2])$"

# Default trial schemes used when the operator has not saved any scheme yet.
# Old scheme: a flat tariff with a high monthly threshold.
# New scheme: a 24-hour time-of-use schedule (valley / flat / peak / high).
# With the bundled sample this yields a mixed outcome: daytime/evening-heavy
# meters rise while the valley-heavy cold-storage meter falls slightly.
DEFAULT_OLD_PRICES = ["0.55"] * 24
DEFAULT_OLD_THRESHOLD = "3000"   # kWh
DEFAULT_OLD_SURCHARGE = "0.05"   # 元/kWh

DEFAULT_NEW_PRICES = [
    # hour start 00 .. 23
    "0.30", "0.30", "0.30", "0.30", "0.30", "0.30", "0.30", "0.30",  # 00-07 谷
    "0.55", "0.55",                                                    # 08-09 平
    "0.80", "0.80", "0.80", "0.80", "0.80",                            # 10-14 峰
    "0.55", "0.55", "0.55",                                            # 15-17 平
    "0.90", "0.90", "0.90", "0.90",                                    # 18-21 高
    "0.55", "0.55",                                                    # 22-23 平
]
DEFAULT_NEW_THRESHOLD = "2000"   # kWh
DEFAULT_NEW_SURCHARGE = "0.15"   # 元/kWh


def default_db_path() -> Path:
    raw = os.environ.get("DB_PATH")
    if raw:
        return Path(raw)
    return BASE_DIR / "data" / "energy.db"
