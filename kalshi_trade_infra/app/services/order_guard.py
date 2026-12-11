"""Order guard: what the exchange has resting vs what our live paths think is resting.

Every live path keeps its own idea of its resting orders (the mention pilot in app_mention_pilot_orders,
the BTC maker in memory, the engine in app_order_intents). On 2026-11-25 the BTC maker's cancels went to
the wrong shard, Kalshi answered 404, the maker booked them as gone, and orders stacked to a net 21 on one
contract before anyone noticed. Each path now checks its own cancels, but nothing looked at the exchange
from the outside. This module is that outside look, shared by every path:

- An order carrying one of OUR client prefixes that our records say should NOT be resting is a ghost
  (cancelled-but-alive, from a dead run, or from a path that is switched off). Ghosts older than
  GRACE_S are cancelled, routed by market_ticker so the cancel reaches the right shard.
- A ghost that survives MAX_CANCEL_TRIES cancels means cancels are not landing: the runner turns the
  shared kill switch on (new buys and pilot asks stop) and raises an urgent alert.
- While the kill switch is on, every one of our resting orders except risk-reducing exits is a ghost.
- Orders without our prefixes (placed by hand in the Kalshi app) are reported, never touched.

Pure logic: the runner (app.order_guard_run) does the I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Set

GRACE_S = 30.0            # a path writes its row right after the POST; a younger order is left alone
MAX_CANCEL_TRIES = 2      # a ghost still resting after this many cancels: cancels are not landing

MENTION_PREFIX = "mp-"    # app.services.mention_pilot.CLIENT_PREFIX
MENTION_EXIT_PREFIX = "mpx-"   # mention_pilot.EXIT_PREFIX: bids that close a NO position (reduce risk)
MAKER_PREFIX = "tbm-"     # app.btc_maker_pilot_run.CLIENT_PREFIX
DECIDED_PREFIX = "dv-"    # app.services.decided_live.CLIENT_PREFIX (decided Vercel markets pilot)

OK, GHOST, EXIT, FOREIGN, YOUNG = "ok", "ghost", "exit", "foreign", "young"


@dataclass
class Known:
    """What our records say should be resting right now."""
    mention_resting: Set[str] = field(default_factory=set)     # order_ids with status 'resting'
    mention_all: Set[str] = field(default_factory=set)         # every order_id the pilot ever posted
    engine_sent: Set[str] = field(default_factory=set)         # client ids of intents still 'sent'
    engine_all: Set[str] = field(default_factory=set)          # client ids of every intent
    maker_live: bool = False                                   # the BTC maker is allowed real orders
    decided_live: bool = False                                 # the decided-markets pilot is allowed real orders
    kill_switch: bool = False


@dataclass
class Verdict:
    order_id: str
    ticker: str
    client_order_id: str
    kind: str
    why: str
    age_s: Optional[float]
    remaining: float
    yes_price: Optional[float]
    side: str

    def as_dict(self) -> Dict:
        return dict(order_id=self.order_id, ticker=self.ticker, client_order_id=self.client_order_id,
                    kind=self.kind, why=self.why, age_s=None if self.age_s is None else round(self.age_s, 1),
                    remaining=self.remaining, yes_price=self.yes_price, side=self.side)


def _ts(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _f(v) -> Optional[float]:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def path_of(client_order_id: str, known: Known) -> Optional[str]:
    """Which of our live paths placed the order, or None when it is not ours."""
    c = client_order_id or ""
    if c.startswith(MENTION_EXIT_PREFIX):
        return "mention_exit"
    if c.startswith(MENTION_PREFIX):
        return "mention"
    if c.startswith(MAKER_PREFIX):
        return "maker"
    if c.startswith(DECIDED_PREFIX):
        return "decided"
    if c and c in known.engine_all:
        return "engine"
    return None


def classify(order: Dict, known: Known, now: float) -> Verdict:
    oid = str(order.get("order_id") or "")
    coid = str(order.get("client_order_id") or "")
    created = _ts(order.get("created_time"))
    age = None if created is None else now - created
    remaining = _f(order.get("remaining_count_fp"))
    if remaining is None:
        remaining = _f(order.get("remaining_count")) or 0.0
    yes_px = _f(order.get("yes_price_dollars"))
    side = str(order.get("side") or order.get("action") or "")

    def v(kind: str, why: str) -> Verdict:
        return Verdict(oid, str(order.get("ticker") or ""), coid, kind, why, age, remaining, yes_px, side)

    path = path_of(coid, known)
    if path is None:
        return v(FOREIGN, "no client prefix of ours (manual or unknown): never touched")
    if path == "mention_exit":
        return v(EXIT, "mention pilot exit bid: closes a NO position")
    if age is not None and age < GRACE_S:
        return v(YOUNG, "placed %.0fs ago" % age)
    if known.kill_switch:
        return v(GHOST, "kill switch is on")
    if path == "mention":
        if oid in known.mention_resting:
            return v(OK, "mention pilot resting")
        if oid in known.mention_all:
            return v(GHOST, "mention pilot booked it closed")
        return v(GHOST, "mention prefix but no pilot row")
    if path == "maker":
        return v(OK, "BTC maker live") if known.maker_live else v(GHOST, "BTC maker is not live")
    if path == "decided":
        return v(OK, "decided pilot live") if known.decided_live else v(GHOST, "decided pilot is not live")
    # engine orders are immediate-or-cancel: one resting past the grace is never what the engine meant
    if coid in known.engine_sent:
        return v(GHOST, "engine intent still 'sent' but its IOC order rests")
    return v(GHOST, "engine intent is settled but the order rests")


def review(orders: Iterable[Dict], known: Known, now: float) -> List[Verdict]:
    return [classify(o, known, now) for o in orders
            if str(o.get("status") or "resting") == "resting"]


def collateral(v: Verdict) -> float:
    """Most a resting order can cost if it fills: an ask (sell YES / buy NO) holds 1 - p, a bid holds p."""
    if v.yes_price is None:
        return 0.0
    per = (1.0 - v.yes_price) if v.side in ("ask", "sell", "no") else v.yes_price
    return round(max(0.0, per) * max(0.0, v.remaining), 4)


class Tries:
    """Cancel attempts per ghost across passes. An order that keeps coming back after MAX_CANCEL_TRIES
    cancels means the cancel path is broken for it (wrong shard, dead route)."""

    def __init__(self) -> None:
        self.n: Dict[str, int] = {}

    def note(self, order_id: str) -> int:
        self.n[order_id] = self.n.get(order_id, 0) + 1
        return self.n[order_id]

    def stuck(self, ghost_ids: Iterable[str]) -> List[str]:
        return [o for o in ghost_ids if self.n.get(o, 0) >= MAX_CANCEL_TRIES]

    def forget_gone(self, still_resting: Iterable[str]) -> None:
        keep = set(still_resting)
        self.n = {k: v for k, v in self.n.items() if k in keep}


def summary(verdicts: List[Verdict]) -> Dict:
    by_kind: Dict[str, int] = {}
    exposure: Dict[str, float] = {}
    for v in verdicts:
        by_kind[v.kind] = by_kind.get(v.kind, 0) + 1
        exposure[v.kind] = round(exposure.get(v.kind, 0.0) + collateral(v), 2)
    return {"resting": len(verdicts), "by_kind": by_kind, "collateral_by_kind": exposure}
