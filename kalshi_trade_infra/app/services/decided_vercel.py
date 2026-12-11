"""Decided Vercel markets: after the UTC day ends, Vercel's leaderboard value for that day is final (by 00:01Z),
but Kalshi keeps trading the day's markets (lab shares KX{LAB}{VREQ|VSPEND} to 04:59Z, KXOPENSOURCESHARE to
14:00Z). Desk study 2026-12-07 (37 lab days, 61 OSS days): sellers hit bids on the settled winner at <= 95c
~1,000 contracts/day; settles agreed with the page on 100% of prints when |value - strike| >= 0.2pp.

Pure logic here (no I/O): parse the live API, map each market to its final value, pick the winning side,
and plan resting bids. The runner (app.decided_watch_run) does the HTTP and S3.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Tuple

LABS = {"ANTH": "anthropic", "GOOG": "google", "OPEN": "openai", "DEEP": "deepseek", "ZAI": "zai", "MOON": "moonshotai"}
METRICS = {"VREQ": "requests", "VSPEND": "cost"}
OSS_SERIES = "KXOPENSOURCESHARE"
MIN_MARGIN = 0.3          # percentage points between the final value and the strike
LEVELS = (0.97, 0.95, 0.90)
_MON = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def lab_events(day: date) -> List[Tuple[str, str, str]]:
    """(event_ticker, lab, metric) for the 12 lab-share dailies of ``day``; ticker date = the day itself."""
    tag = "%02d%s%02d" % (day.day, _MON[day.month - 1], day.year % 100)
    return [("KX%s%s-%s" % (l, m, tag), LABS[l], METRICS[m]) for l in LABS for m in METRICS]


def oss_event(day: date) -> str:
    """KXOPENSOURCESHARE for ``day`` is dated by its close (the next day), YYMONDD."""
    d = day + timedelta(days=1)
    return "%s-%02d%s%02d" % (OSS_SERIES, d.year % 100, _MON[d.month - 1], d.day)


def api_values(rows: Iterable[Dict], day: date) -> Dict[Tuple[str, str], float]:
    """Vercel gateway-model-leaderboard rows -> {(metric, name): share %} for ``day``."""
    out: Dict[Tuple[str, str], float] = {}
    iso = day.isoformat()
    for r in rows or []:
        if str(r.get("day", ""))[:10] != iso:
            continue
        for name, v in r.get("chef_values") or []:
            out[(r.get("metric"), name)] = float(v)
    return out


def is_final(prev: Optional[Dict], cur: Dict, now_utc_minute: int, tol: float = 1e-6) -> bool:
    """Final once the day is over (>= 00:02Z) and two reads at least a poll apart agree."""
    if not prev or not cur or now_utc_minute < 2:
        return False
    keys = set(prev) | set(cur)
    return all(k in prev and k in cur and abs(prev[k] - cur[k]) <= tol for k in keys)


def winner(value: float, strike: float, min_margin: float = MIN_MARGIN) -> Optional[str]:
    """'yes' / 'no' for an 'above strike' market, or None when too close to call safely."""
    if value is None or strike is None or abs(value - strike) < min_margin:
        return None
    return "yes" if value > strike else "no"


def side_book(m: Dict, side: str) -> Tuple[Optional[float], Optional[float]]:
    """(best bid, best ask) in dollars for buying ``side`` of a Kalshi market row."""
    def f(k):
        v = m.get(k + "_dollars")
        if v is None and m.get(k) is not None:
            v = float(m[k]) / 100.0
        return float(v) if v not in (None, "") else None
    yb, ya = f("yes_bid"), f("yes_ask")
    if side == "yes":
        return yb, ya
    return (None if ya is None else round(1 - ya, 4)), (None if yb is None else round(1 - yb, 4))


def plan(markets: List[Dict], value_of, levels=LEVELS, qty: int = 3, budget: float = 30.0) -> List[Dict]:
    """Resting-bid plan on the decided winner of each market. ``value_of(market) -> final value or None``.
    One bid per market at the highest level that beats the current best bid on our side (never above the
    best ask: then the ask is cheaper and the row is marked take). Stops at ``budget`` dollars of collateral."""
    out, used = [], 0.0
    for m in sorted(markets, key=lambda m: m.get("ticker", "")):
        k = m.get("floor_strike")
        side = winner(value_of(m), None if k is None else float(k))
        if not side:
            continue
        bid, ask = side_book(m, side)
        if ask is not None and ask <= levels[0]:
            price, action = ask, "take"
        else:
            price = next((lv for lv in levels if bid is None or lv > bid), None)
            action = "bid"
            if price is None:
                continue
        cost = price * qty
        if used + cost > budget:
            break
        used += cost
        out.append(dict(ticker=m["ticker"], side=side, action=action, price=round(price, 2), qty=qty,
                        strike=float(k), value=value_of(m), best_bid=bid, best_ask=ask))
    return out
