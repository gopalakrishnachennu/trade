"""Once-a-day analyst snapshot plus auto-demote of losing active skip rules.

Safe to run from strategy_lab (non-critical) or as:
    PYTHONPATH=src .venv/bin/python scripts/daily_review.py --data data
Never trips HALT.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def reviews_dir(data_dir: Path) -> Path:
    d = Path(data_dir) / "reviews"
    d.mkdir(parents=True, exist_ok=True)
    return d


def last_review_path(data_dir: Path) -> Path:
    return reviews_dir(data_dir) / "last_daily_review.json"


def should_run_today(data_dir: Path, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(ET)
    day = now.astimezone(ET).date().isoformat()
    p = last_review_path(data_dir)
    try:
        rec = json.loads(p.read_text())
        return rec.get("day") != day
    except Exception:
        return True


def _atomic(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str))
    os.replace(tmp, path)


def drop_losing_rules(data_dir: Path, *, min_applied: int = 20, actor: str = "daily_review") -> list[dict]:
    """Auto-demote any active rule whose live net contribution is negative over ≥ min_applied trades."""
    from . import rules_lab as rl
    events = []
    shadow = rl.load_shadow(data_dir)
    for p in list(rl.load_queue(data_dir)):
        if p.get("status") != "active":
            continue
        pid = p.get("id")
        book = shadow.get(pid) or p.get("shadow") or {}
        applied = int(book.get("applied") or 0)
        delta = float(book.get("pnl") or 0) - float(book.get("champ_pnl") or 0)
        rec = {
            "id": pid, "name": (p.get("rule") or {}).get("name") or pid,
            "applies_to": (p.get("rule") or {}).get("applies_to"),
            "applied": applied, "trades": int(book.get("trades") or 0),
            "pnl": book.get("pnl"), "champ_pnl": book.get("champ_pnl"),
            "contribution": round(delta, 2),
            "action": "keep",
        }
        if applied >= min_applied and delta < 0:
            rl.set_status(data_dir, pid, "demoted", actor=actor,
                          note=f"daily review: live contribution {delta:+.2f} over {applied} applied trades")
            rec["action"] = "auto_demoted"
        events.append(rec)
    return events


def run_daily_review(data_dir: Path, cfg=None, bus=None, *, force: bool = False,
                     now: Optional[datetime] = None) -> dict:
    """Write a dated snapshot + drop-losing-rules report. Idempotent per calendar day unless force."""
    now = now or datetime.now(ET)
    if not force and not should_run_today(data_dir, now):
        return {"ok": True, "skipped": True, "day": now.astimezone(ET).date().isoformat()}
    data_dir = Path(data_dir)
    day = now.astimezone(ET).date().isoformat()
    report: dict[str, Any] = {
        "day": day, "ts": time.time(),
        "ts_et": now.astimezone(ET).strftime("%Y-%m-%d %I:%M:%S %p %Z"),
        "ok": True,
    }
    # Analyst snapshot (best-effort; a failure must not block demotion).
    try:
        import scripts.analyst_snapshot as snap  # may fail if not on path
    except Exception:
        snap = None
    try:
        # Import via running the snapshot helpers inline to avoid scripts-as-package issues.
        from . import attribution as attr
        from . import learning_runtime as learn
        from . import patterns as pat
        from . import rules_lab as rl
        from . import strategies as strat
        from .store import Store
        from .config import load_config
        if cfg is None:
            cfg = load_config("config.yaml")
        sqlite = data_dir / "paper_trades.sqlite"
        ev_csv = data_dir / "evaluations.csv"
        store = Store(sqlite, data_dir / "paper_trades.csv", ev_csv, data_dir / "equity.csv")
        existing = store.all_attributions()
        tagged = []
        for o in store.all_orders():
            if o.status != "settled" or o.pnl_usd is None:
                continue
            rec = existing.get(o.id) or {}
            tagged.append({
                "order_id": o.id, "primary": rec.get("primary_reason") or rec.get("primary"),
                "tags": rec.get("tags") or [], "pnl_usd": o.pnl_usd, "cost_usd": o.cost_usd,
                "asset": o.asset, "horizon": o.horizon, "side": o.side,
                "outcome": o.result or ("win" if o.pnl_usd > 0 else "loss"),
            })
        report["attribution"] = attr.summarize(tagged) if tagged else {}
        settled = [o for o in store.all_orders() if o.status == "settled" and o.pnl_usd is not None]
        report["ledger"] = {
            "settled": len(settled),
            "pnl": round(sum(o.pnl_usd for o in settled), 2),
            "wins": sum(1 for o in settled if o.pnl_usd > 0),
            "losses": sum(1 for o in settled if o.pnl_usd <= 0),
            "open": sum(1 for o in store.all_orders() if o.status == "open"),
        }
        report["active_strategy"] = strat.read_active(data_dir).get("active")
    except Exception as e:
        report["snapshot_error"] = f"{type(e).__name__}: {e}"

    report["rules"] = drop_losing_rules(data_dir)
    demoted = [r for r in report["rules"] if r.get("action") == "auto_demoted"]
    report["demoted"] = [r["id"] for r in demoted]

    outp = reviews_dir(data_dir) / f"daily-{day}.json"
    _atomic(outp, report)
    _atomic(last_review_path(data_dir), {"day": day, "ts": time.time(), "path": str(outp)})
    if bus is not None:
        try:
            msg = f"daily review {day}: {len(demoted)} rule(s) demoted" if demoted else f"daily review {day}: no losing rules"
            bus.event("review", "daily_review", msg, kind="daily_review")
        except Exception:
            pass
    return report


def maybe_run_daily_review(data_dir: Path, cfg=None, bus=None) -> Optional[dict]:
    if not should_run_today(data_dir):
        return None
    try:
        return run_daily_review(data_dir, cfg, bus)
    except Exception:
        return None
