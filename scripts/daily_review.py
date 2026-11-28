#!/usr/bin/env python3
"""Run the daily analyst snapshot + drop-losing-rules report.

    PYTHONPATH=src .venv/bin/python scripts/daily_review.py --data data [--force]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from polymarket_bot.config import load_config  # noqa: E402
from polymarket_bot.daily_review import run_daily_review  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=None)
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    data_dir = Path(a.data) if a.data else cfg.sqlite_path.parent
    rec = run_daily_review(data_dir, cfg, force=a.force)
    print(json.dumps(rec, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
