"""LIVE pilot on decided Vercel AI-share markets: pure logic (no I/O). The runner is app.decided_live_run.

Todd 2026-12-11 21:56Z picked "Yes, live after one clean paper night" on the card: "I build it, run one
night on paper, then go live on idle cash: max $30 in bids, only results 0.3+ points from the strike, stop
at -$5 total." The limits below are that approval. They are constants on purpose: raising one is a code
change and needs Todd again.

The pilot only ever BUYS the decided winner (YES above the strike, NO below it), one order per market per
day, at most QTY contracts, never above MAX_PRICE. It never sells, so a position is held to settlement.
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional

MAX_COLLATERAL_USD = 30.0     # resting bids + filled-but-unsettled cost, all days together
LOSS_STOP_USD = 5.0           # total P&L (settled + open marked at our bid) at or below -5 halts for good
MAX_PRICE = 0.97              # never pay more for a decided contract
QTY = 3                       # contracts per market per day
CLIENT_PREFIX = "dv-"         # app.services.order_guard.DECIDED_PREFIX
OSS_PREFIX = "KXOPENSOURCESHARE-"


def is_oss(ticker: str) -> bool:
    return str(ticker or "").startswith(OSS_PREFIX)


def fill_price(fill: Dict, side: str) -> Optional[float]:
    """What one contract of ``side`` cost in a /portfolio/fills row (the wire speaks the YES leg)."""
    try:
        if side == "yes":
            v = fill.get("yes_price_dollars")
            return float(v) if v is not None else 1.0 - float(fill["no_price_dollars"])
        v = fill.get("no_price_dollars")
        return float(v) if v is not None else 1.0 - float(fill["yes_price_dollars"])
    except (TypeError, ValueError, KeyError):
        return None


def tradable(m: Dict, now_ts: float, close_ts: Optional[float]) -> bool:
    """An open 'above strike' market on shard 0 that is not about to close."""
    if m.get("status") not in ("active", "open"):
        return False
    if m.get("strike_type") != "greater" or m.get("floor_strike") is None or m.get("cap_strike") is not None:
        return False
    if int(m.get("exchange_index") or 0) != 0:
        return False
    return close_ts is not None and close_ts - now_ts > 180


def pnl(state: Dict, marks: Dict[str, Optional[float]]) -> Dict:
    """Money of the pilot from its own state: settled lots at their result, open lots at our side's bid in
    ``marks`` (ticker -> bid for our side). A lot with no mark (no bid, or the market closed and awaits its
    result) counts at cost: an empty book after the close must not read as a total loss and halt the pilot."""
    settled = open_mark = open_cost = 0.0
    for f in (state.get("fills") or {}).values():
        q, px, fee = float(f["qty"]), float(f["price"]), float(f.get("fee") or 0)
        res = (state.get("results") or {}).get(f["ticker"])
        if res in ("yes", "no"):
            settled += q * ((1.0 if res == f["side"] else 0.0) - px) - fee
        else:
            bid = marks.get(f["ticker"])
            open_mark += q * ((px if bid is None else bid) - px) - fee
            open_cost += q * px
    return dict(settled=round(settled, 4), open_mark=round(open_mark, 4), total=round(settled + open_mark, 4),
                open_cost=round(open_cost, 4))


def resting_collateral(state: Dict) -> float:
    out = 0.0
    for o in (state.get("orders") or {}).values():
        if o.get("status") == "resting":
            out += max(0.0, float(o["qty"]) - float(o.get("filled") or 0)) * float(o["price"])
    return out


def stray_collateral(orders: Iterable[Dict]) -> float:
    """What resting exchange orders (raw /portfolio/orders rows) can cost: a bid holds its YES price, an
    ask (a NO buy) holds 1 - its YES price."""
    out = 0.0
    for o in orders:
        try:
            yes = float(o.get("yes_price_dollars"))
            rem = float(o.get("remaining_count_fp") or o.get("remaining_count") or 0)
        except (TypeError, ValueError):
            out += QTY * MAX_PRICE      # unreadable: assume the most one of our orders can hold
            continue
        per = (1.0 - yes) if str(o.get("side") or "") in ("ask", "no") else yes
        out += rem * per
    return out


def room(state: Dict, money: Dict, cash: Optional[float]) -> float:
    """Dollars of new bids allowed now: the $30 cap less what is tied up, never more than shard-0 cash."""
    left = MAX_COLLATERAL_USD - resting_collateral(state) - money["open_cost"]
    if cash is not None:
        left = min(left, cash)
    return max(0.0, left)


def should_halt(money: Dict) -> bool:
    return money["total"] <= -LOSS_STOP_USD


def to_cancel(state: Dict, minute: int, day_iso: str, lab_end: int, oss_end: int) -> List[str]:
    """Resting orders past their window: another day's, labs after lab_end, OSS after oss_end."""
    out = []
    for oid, o in (state.get("orders") or {}).items():
        if o.get("status") != "resting":
            continue
        end = oss_end if is_oss(o["ticker"]) else lab_end
        if o.get("day") != day_iso or minute > end:
            out.append(oid)
    return out


def ordered_today(state: Dict, day_iso: str) -> set:
    return {o["ticker"] for o in (state.get("orders") or {}).values() if o.get("day") == day_iso}


def safe_rows(plan_rows: Iterable[Dict]) -> List[Dict]:
    """Last check on what the plan wants to send: buy-only prices in (0, MAX_PRICE], qty <= QTY."""
    out = []
    for r in plan_rows:
        p = float(r["price"])
        if r["side"] in ("yes", "no") and 0.0 < p <= MAX_PRICE and 0 < int(r["qty"]) <= QTY:
            out.append(r)
    return out
