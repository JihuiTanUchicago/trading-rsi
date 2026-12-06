"""Cross-leg consistency on live order books (PAPER, no orders): ladders, bracket sets and game vs spread.

The desk tape (18 days, prints only) shows two numbers. Breaks that a second print confirmed 0.5-10s later
are worth ~$3.6/day at 3 contracts. Every break seen on prints, confirmed or not, is worth ~$100/day, and
most of that is in-play sports. On the recorded Bitcoin books the print method and the true book both
show ~0, so prints do not invent breaks. What prints cannot show is whether the size was there. This
module reads the real top of book (price and size) of whole events and counts the breaks a taker could
have hit.

Structures (all inside one event, from the /markets rows of that event):
- ladder: "greater"/"greater_or_equal" legs of one subject (the letters that open the ticker suffix:
  team totals list ATL96 and MIA101 in one event), ordered by floor_strike. YES on a lower strike is
  implied by YES on a higher one, so buying YES on the lower strike at its ask and NO on the higher strike
  at 1 - its bid pays at least $1 in every outcome. "less" legs are the mirror image, ordered by cap.
- bracket: one "less" leg, a contiguous chain of "between" legs and one "greater" leg. Exactly one pays,
  so buying every YES pays $1 and buying every NO pays N - 1.
- cross: a spread ladder (KX...SPREAD, full game) is preceded by the same team's game-winner market
  (KX...GAME): winning by over X implies winning.
- pair: a game-winner event (KX...GAME) with exactly two team legs, no draw (basketball, college football):
  exactly one pays, so YES on both pays $1 and NO on both pays $1.

A break is net of the taker fee for one QTY-contract order per leg (Kalshi ceils each order to the
cent), and every leg must show at least QTY contracts at the price used.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Callable, Dict, Iterable, List, Optional, Tuple

QTY = 3
PERIOD_TAGS = ("1H", "2H", "1Q", "2Q", "3Q", "4Q")


def _num(v) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def quote(m: Dict) -> Tuple[Optional[float], float, Optional[float], float]:
    """(yes_bid, bid size, yes_ask, ask size) of a /markets row; a price outside (0, 1) is no quote."""
    def px(k):
        v = _num(m.get(k + "_dollars"))
        if v is None:
            v = _num(m.get(k))
            v = v / 100.0 if v is not None and v > 1.0 else v
        return v if v is not None and 0.0 < v < 1.0 else None

    def sz(k):
        v = _num(m.get(k + "_size_fp"))
        return v if v is not None else (_num(m.get(k + "_size")) or 0.0)
    return px("yes_bid"), sz("yes_bid"), px("yes_ask"), sz("yes_ask")


def subject(m: Dict) -> str:
    t = str(m.get("ticker") or "")
    e = str(m.get("event_ticker") or "")
    suffix = t[len(e) + 1:] if t.startswith(e + "-") else t.rsplit("-", 1)[-1]
    return re.match(r"[A-Za-z]*", suffix).group(0)


def structures(markets: Iterable[Dict]) -> Dict[str, List]:
    """{"ladder": [(key, [rows low -> high])], "bracket": [(key, [rows])], "cross": [(key, [game row, spread rows])]}."""
    by_event: Dict[str, List[Dict]] = defaultdict(list)
    tick: Dict[str, Dict] = {}
    for m in markets:
        if m.get("event_ticker") and m.get("ticker"):
            by_event[m["event_ticker"]].append(m)
            tick[m["ticker"]] = m
    out: Dict[str, List] = {"ladder": [], "bracket": [], "cross": [], "pair": []}
    for e, ms in by_event.items():
        groups: Dict[str, List[Dict]] = defaultdict(list)
        for m in ms:
            groups[subject(m)].append(m)
        for subj, g in groups.items():
            st = {m.get("strike_type") for m in g}
            legs = None
            if st <= {"greater", "greater_or_equal"} and all(_num(m.get("floor_strike")) is not None for m in g):
                legs = sorted(g, key=lambda m: _num(m["floor_strike"]))
                keys = [_num(m["floor_strike"]) for m in legs]
            elif st <= {"less", "less_or_equal"} and all(_num(m.get("cap_strike")) is not None for m in g):
                legs = sorted(g, key=lambda m: -_num(m["cap_strike"]))
                keys = [_num(m["cap_strike"]) for m in legs]
            if legs and len(legs) >= 2 and len(set(keys)) == len(keys):
                out["ladder"].append(("%s|%s" % (e, subj), legs))
                series = e.split("-")[0]
                if series.endswith("SPREAD") and not any(p in series for p in PERIOD_TAGS) and subj:
                    game = tick.get("%s-%s-%s" % (series.replace("SPREAD", "GAME"), e[len(series) + 1:], subj))
                    if game is not None and st <= {"greater", "greater_or_equal"}:
                        out["cross"].append(("%s|%s" % (e, subj), [game] + legs))
        if e.split("-")[0].endswith("GAME") and len(ms) == 2 and len(groups) == 2 and all(groups):
            out["pair"].append((e, sorted(ms, key=lambda m: m["ticker"])))
        st_all = {m.get("strike_type") for m in ms}
        if "between" in st_all and st_all <= {"between", "less", "greater"}:
            lo = [m for m in ms if m.get("strike_type") == "less"]
            hi = [m for m in ms if m.get("strike_type") == "greater"]
            mid = [m for m in ms if m.get("strike_type") == "between"]
            if len(lo) == 1 and len(hi) == 1 and mid and all(_num(m.get("floor_strike")) is not None and _num(m.get("cap_strike")) is not None for m in mid):
                mid.sort(key=lambda m: _num(m["floor_strike"]))
                edges = [_num(lo[0].get("cap_strike"))] + [x for m in mid for x in (_num(m["floor_strike"]), _num(m["cap_strike"]))] + [_num(hi[0].get("floor_strike"))]
                if None not in edges and all(0 <= edges[2 * k + 1] - edges[2 * k] <= 1.01 for k in range(len(mid) + 1)):
                    out["bracket"].append((e, lo + mid + hi))
    return out


def _fee(fee: Callable[[int, float], float], p: float, qty: int) -> float:
    return fee(qty, round(p, 4)) / qty


def breaks(markets: Iterable[Dict], fee: Callable[[int, float], float], qty: int = QTY) -> List[Dict]:
    """Every break on this snapshot: one per (structure, best pair) with its net $/contract and legs."""
    out: List[Dict] = []
    s = structures(markets)
    for kind in ("ladder", "cross"):
        for key, legs in s[kind]:
            q = [quote(m) for m in legs]
            best_i, best_a = None, None
            for j in range(1, len(legs)):
                # ladder: cheapest ask among the strictly lower strikes; cross: the game-winner leg only
                i = j - 1 if (kind == "ladder" or j == 1) else None
                if i is not None:
                    a, asz = q[i][2], q[i][3]
                    if a is not None and asz >= qty and (best_a is None or a < best_a):
                        best_i, best_a = i, a
                b, bsz = q[j][0], q[j][1]
                if best_a is None or b is None or bsz < qty:
                    continue
                net = b - best_a - _fee(fee, best_a, qty) - _fee(fee, 1.0 - b, qty)
                if net > 1e-9:
                    out.append(dict(kind=kind, key=key, buy_yes=legs[best_i]["ticker"], buy_no=legs[j]["ticker"],
                                    ask=best_a, bid=b, net=round(net, 4),
                                    exp=legs[j].get("expected_expiration_time") or legs[j].get("close_time")))
    for label, key, legs in [("bracket", k, v) for k, v in s["bracket"]] + [("pair", k, v) for k, v in s["pair"]]:
        q = [quote(m) for m in legs]
        exp = legs[0].get("expected_expiration_time") or legs[0].get("close_time")
        if all(x[2] is not None and x[3] >= qty for x in q):
            net = 1.0 - sum(x[2] + _fee(fee, x[2], qty) for x in q)
            if net > 1e-9:
                out.append(dict(kind=label + "_buy", key=key, legs=len(legs), net=round(net, 4), exp=exp))
        if all(x[0] is not None and x[1] >= qty for x in q):
            net = sum(x[0] - _fee(fee, 1.0 - x[0], qty) for x in q) - 1.0
            if net > 1e-9:
                out.append(dict(kind=label + "_sell", key=key, legs=len(legs), net=round(net, 4), exp=exp))
    return out


def episode_key(b: Dict) -> str:
    return "%s|%s|%s|%s" % (b["kind"], b["key"], b.get("buy_yes", ""), b.get("buy_no", ""))


class Tracker:
    """Breaks across snapshots. An episode opens when a key first shows and closes when a snapshot no
    longer shows it. An episode seen on two snapshots in a row sat in the book for at least one poll
    interval, so a taker who acted on first sight would have filled: those are the executable ones, and
    their value is the smaller net of the first two looks."""

    def __init__(self) -> None:
        self.open: Dict[str, Dict] = {}

    def update(self, found: List[Dict], ts: float) -> List[Dict]:
        closed = []
        now = {episode_key(b): b for b in found}
        for k, ep in list(self.open.items()):
            if k not in now:
                closed.append(self._close(self.open.pop(k), ts))
        for k, b in now.items():
            ep = self.open.get(k)
            if ep is None:
                self.open[k] = dict(b, first_ts=ts, last_ts=ts, looks=1, first_net=b["net"], best_net=b["net"], exec_net=None)
            else:
                ep.update(last_ts=ts, looks=ep["looks"] + 1, best_net=max(ep["best_net"], b["net"]))
                if ep["exec_net"] is None:
                    ep["exec_net"] = min(ep["first_net"], b["net"])
        return closed

    def flush(self, ts: float) -> List[Dict]:
        out = [self._close(ep, ts) for ep in self.open.values()]
        self.open = {}
        return out

    @staticmethod
    def _close(ep: Dict, ts: float) -> Dict:
        ep = dict(ep, closed_ts=ts)
        ep.pop("net", None)
        return ep


def summarize(episodes: List[Dict], qty: int = QTY) -> Dict:
    """Totals by kind: episodes, executable ones (two looks), and their $ at qty contracts."""
    by: Dict[str, Dict] = defaultdict(lambda: dict(episodes=0, executable=0, usd=0.0))
    for ep in episodes:
        r = by[ep["kind"]]
        r["episodes"] += 1
        if ep.get("exec_net") is not None:
            r["executable"] += 1
            r["usd"] = round(r["usd"] + qty * ep["exec_net"], 2)
    return dict(by)
