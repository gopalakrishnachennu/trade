"""Persist full top-of-book bids (and asks) for exit replay.

Evaluations.csv only stores ask + spread at a throttled cadence and has no
depth. This writer records the live BBO and visible sizes every book-feed
poll (~2s) so later exit policies can be replayed without reconstruction.
Failures are logged and swallowed — a quote write must never trip HALT.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from .archive import append_csv_locked
from .models import Book, BookLevel

log = logging.getLogger("polymarket_bot")
ET = ZoneInfo("America/New_York")

QUOTE_FIELDS = [
    "ts", "market_slug", "asset", "horizon",
    "up_bid", "up_ask", "down_bid", "down_ask",
    "up_bid_sz", "up_ask_sz", "down_bid_sz", "down_ask_sz",
    "spread", "quote_lag_seconds", "source",
]


def quotes_csv(data_dir: Path) -> Path:
    return Path(data_dir) / "quotes.csv"


def row_from_book(ts: str, slug: str, book: Book, *, asset: str = "", horizon: str = "",
                  lag: Optional[float] = None, source: str = "") -> dict[str, Any]:
    up_levels = book.bids or []
    down_from_offers = book.offers or []
    up_bid_sz = (sum(l.qty for l in up_levels) if up_levels else float(book.bid_shares or 0.0))
    up_ask_sz = (sum(l.qty for l in down_from_offers) if down_from_offers else float(book.ask_shares or 0.0))
    # Complementary Down bid size ≈ Up ask size; Down ask size ≈ Up bid size.
    return {
        "ts": ts,
        "market_slug": slug,
        "asset": asset,
        "horizon": horizon,
        "up_bid": book.mark_price("up"),
        "up_ask": book.up_ask,
        "down_bid": book.mark_price("down"),
        "down_ask": book.down_ask,
        "up_bid_sz": up_bid_sz or "",
        "up_ask_sz": up_ask_sz or "",
        "down_bid_sz": up_ask_sz or "",
        "down_ask_sz": up_bid_sz or "",
        "spread": book.spread,
        "quote_lag_seconds": lag if lag is not None else "",
        "source": source or "",
    }


def write_quotes(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for row in rows:
        append_csv_locked(path, QUOTE_FIELDS, {k: row.get(k, "") for k in QUOTE_FIELDS})


def record_books(data_dir: Path, books: dict[str, Any], markets: list, *,
                 now: Optional[datetime] = None) -> int:
    """Write one row per live book. `books` is slug → Book or codec dict."""
    now = now or datetime.now(ET)
    ts = now.isoformat(timespec="milliseconds")
    by_slug = {}
    for m in markets or []:
        if hasattr(m, "slug"):
            by_slug[m.slug] = m
        elif isinstance(m, dict) and m.get("slug"):
            by_slug[m["slug"]] = m
    rows = []
    for slug, raw in (books or {}).items():
        if raw is None:
            continue
        if isinstance(raw, Book):
            book = raw
            lag = None
            source = ""
        elif isinstance(raw, dict):
            book = _book(raw)
            if book is None:
                continue
            lag = raw.get("quote_lag_seconds")
            source = str(raw.get("quote_source") or "")
        else:
            continue
        m = by_slug.get(slug)
        asset = getattr(m, "asset", None) or (m.get("asset") if isinstance(m, dict) else "") or ""
        horizon = getattr(m, "horizon", None) or (m.get("horizon") if isinstance(m, dict) else "") or ""
        rows.append(row_from_book(ts, slug, book, asset=asset, horizon=horizon, lag=lag, source=source))
    if not rows:
        return 0
    try:
        write_quotes(quotes_csv(Path(data_dir)), rows)
    except Exception:
        log.warning("quotes write failed", exc_info=True)
        return 0
    return len(rows)


def _book(d: dict) -> Optional[Book]:
    if not d:
        return None
    bids = [BookLevel(price=float(x["price"]), qty=float(x["qty"]))
            for x in (d.get("bids") or []) if isinstance(x, dict) and x.get("price") is not None]
    offers = [BookLevel(price=float(x["price"]), qty=float(x["qty"]))
              for x in (d.get("offers") or []) if isinstance(x, dict) and x.get("price") is not None]
    return Book(
        slug=d.get("slug") or "",
        best_bid=d.get("best_bid") if d.get("best_bid") is not None else d.get("up_bid"),
        best_ask=d.get("best_ask") if d.get("best_ask") is not None else d.get("up_ask"),
        long_quote=d.get("long_quote") if d.get("long_quote") is not None else d.get("up_ask"),
        short_quote=d.get("short_quote") if d.get("short_quote") is not None else d.get("down_ask"),
        bid_shares=float(d.get("bid_shares") or d.get("up_bid_sz") or 0) or 0.0,
        ask_shares=float(d.get("ask_shares") or d.get("up_ask_sz") or 0) or 0.0,
        bids=bids,
        offers=offers,
    )


