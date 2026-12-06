"""Prop desk structural scan: who loses on Kalshi, cell by cell, from the public trade tape.

Method (the one that found the mention YES-seller, generalised): every trade print has a taker who
paid the print price and a maker on the other side. Once the market settles, the maker's gross P&L
on that print is (taker price - taker payout) per contract. Sum it over a well-defined cell of prints
(series x taker side x price band x time to close x state flags) and you know whether resting on
the other side of that flow made money, before any model or LLM is involved.

Cells (all ex-ante, readable from the public tape at the print's time):
- side    taker bought YES ("yes") or NO ("no")
- band    the taker's price (YES price for "yes", NO price for "no"), BANDS edges
- ttc     hours from the print to the market's ex-ante end ("past" once that time has gone by): the
          scheduled close_time for a market that cannot close early, expected_expiration_time for
          one that can. Never the close_time of a settled early-closing market: it is the ACTUAL
          close, so "last 15 minutes before close" means "the match was about to end", a
          look-ahead (#839). v1 fell for it whenever the match ended before its scheduled time
          (most tennis/esports): every "<15m" late-longshot lead was that leak (fixed 2026-12-04).
          An early-closing market with no expected_expiration_time has no ttc and is left out.
- live    "live" once any market of the event printed >= 90c right after a print < 70c in that
          market (the mention trigger, generalised: something in the event just got decided);
          "pre" before that (within the same tape day; a day that starts live is caught by its jump)
- move    the market's price 5 minutes earlier vs this print: "chase" (taker buys in the direction
          of a >= 10c move), "fade" (against it), "flat"
- size    print size <= 10 contracts ("small") or more ("large")

Money, in the unit a small desk actually trades (v2, 2026-12-04; v1 credited us every contract of
every print and found leads that were really a few huge-volume markets):
- fill model: back of the queue. A print fills us only when the price level it hit was cleared, i.e.
  the next print on the same taker side at a different price, within FILL_W seconds, is beyond it
  (a later YES taker paying more, or a later NO taker paying more). An order joined at the back of
  that level would have filled in the sweep. No cent of improvement is assumed (IMPROVE_C = 0).
- size cap: one resting order of QTY contracts per market, taker side, band and ttc. It fills on the
  first QTY cleared contracts in time order and never again, so a market weighs the same whether it
  traded 10 contracts or 100,000.
- maker net per contract = taker price - taker payout - the small-size maker fee (QTY contracts,
  cent-ceiled per order, 1.75% schedule, charged everywhere to stay conservative).
- tail count: per filled market, did the taker win, and what did the price say. A rare-loss payoff
  (selling 5c longshots) has a clustered t that looks huge until the first loss; the lead also has
  to show fewer taker wins than the prices implied (one-sided binomial z, normal approximation).
- volume view: nv/gv keep the old all-volume gross for comparison only, never for a decision.

Statistics are event-clustered (an event's markets settle together, so prints are not independent):
    m = sum(net) / sum(n)    var = sum_e (net_e - m n_e)^2 * k/(k-1) / sum(n)^2
which only needs per-event sums, so the daily cell files are additive across tape days.

Leads: discovery = events first seen before the holdout cut, holdout = after. A lead needs
discovery m > 0 with Benjamini-Hochberg q <= FDR over every tested cell, at least MIN_EV_DISC
discovery events, fewer taker wins than priced (tail z <= -TAIL_Z), and a holdout with the same
sign, t >= HOLD_T and MIN_EV_HOLD events. Every lead is frozen into the ledger with its first-seen
date and a power-sized judge_at (events needed to see HALF the discovery effect at 80% power,
one-sided 5%, never below FORWARD_JUDGE_EVENTS); its forward number is the same cell on events
first seen after that date, judged ONCE at judge_at.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

BANDS = [0.0, 0.05, 0.10, 0.20, 0.35, 0.50, 0.65, 0.80, 0.90, 0.95, 1.0001]
BAND_LABELS = ["00-05", "05-10", "10-20", "20-35", "35-50", "50-65", "65-80", "80-90", "90-95", "95-100"]
TTC = [-1e12, 0.0, 0.25, 1.0, 4.0, 24.0, 72.0, 1e12]
TTC_LABELS = ["past", "<15m", "15m-1h", "1-4h", "4-24h", "1-3d", "3d+"]
QTY = 3
MAKER_RATE = 0.0175
IMPROVE_C = 0.0     # back-of-queue fills at the printed level: no improvement assumed (v1 used 1c)
FILL_W = 60.0       # seconds within which the level must be cleared for a back-of-queue fill
JUMP_C = 0.10
JUMP_S = 300
TRIG_HI, TRIG_LO = 0.90, 0.70
SMALL = 10

CELL_DIMS = ["side", "band", "ttc", "live", "move", "size"]
# Second cell table (2026-12-06): market age and trading session, two retail-flow mechanisms the first
# table cannot see. Fresh markets are priced by a few early traders before makers arrive; US-night
# hours have thin books while retail flow keeps coming. Kept apart so neither table explodes in size.
AGE = [-1e12, 1.0, 6.0, 24.0, 72.0, 1e12]
AGE_LABELS = ["<1h", "1-6h", "6-24h", "1-3d", "3d+"]
NIGHT_UTC = (5, 13)   # 00:00-08:00 ET (EST): US-night session
EXTRA_DIMS = ["side", "band", "age", "sess"]
# Views tested by the scan: grouping level x the cell dimensions kept. Fixed in advance; every view
# counts toward the BH correction.
VIEWS: List[Tuple[str, Tuple[str, ...]]] = [
    (g, dims)
    for g in ("category", "series")
    for dims in (
        ("side", "band"),
        ("side", "band", "ttc"),
        ("side", "band", "live"),
        ("side", "band", "move"),
        ("side", "band", "size"),
        ("side", "band", "ttc", "live"),
    )
]
VIEWS_EXTRA: List[Tuple[str, Tuple[str, ...]]] = [
    (g, dims)
    for g in ("category", "series")
    for dims in (("side", "band", "age"), ("side", "band", "sess"), ("side", "band", "age", "sess"))
]
MIN_EV_DISC = 30
MIN_EV_HOLD = 15
HOLD_T = 1.5
FDR = 0.10
FORWARD_JUDGE_EVENTS = 60
ALPHA = 0.05
TAIL_Z = 1.645       # one-sided 5%: taker wins below what the prices implied
POWER_Z = 1.645 + 0.842   # one-sided 5% test, 80% power
MAX_JUDGE_EVENTS = 2000


def small_size_fee(p: np.ndarray, qty: int = QTY) -> np.ndarray:
    """Per-contract maker fee for one order of `qty` at price p (Kalshi ceils each order to the cent)."""
    raw = MAKER_RATE * qty * p * (1.0 - p) * 100.0
    return np.ceil(np.round(raw, 6)) / 100.0 / qty


def _ts(s) -> Optional[float]:
    if not s:
        return None
    try:
        return pd.Timestamp(s).timestamp()
    except Exception:
        return None


def result_value(m: Dict) -> Optional[float]:
    """YES payout in dollars for a settled market (None while unsettled). 'scalar' pays its value."""
    r = (m.get("result") or "").lower()
    if r == "yes":
        return 1.0
    if r == "no":
        return 0.0
    if r == "scalar":
        v = m.get("settlement_value_dollars")
        if v is None and m.get("settlement_value") is not None:
            v = float(m["settlement_value"]) / 100.0
        return float(v) if v is not None else None
    return None


def ex_ante_end(m: Dict) -> Optional[float]:
    """The end time a trader could see before the market ended (see the ttc note above). A settled
    early-closing market's close_time is when it actually ended, so it is never used for one."""
    cce = m.get("can_close_early")
    if cce in (False, "false", "False", 0):
        return _ts(m.get("close_time"))
    e = _ts(m.get("expected_expiration_time"))
    if e is not None or cce is not None:
        return e    # can (or may: older market files lack the flag) close early -> the schedule only
    return _ts(m.get("close_time"))


def tape_frame(rows) -> pd.DataFrame:
    """Compact tape rows [ticker, ms, yes_price, count, taker_yes] (or a frame of them) -> sorted frame."""
    df = rows if isinstance(rows, pd.DataFrame) else pd.DataFrame(list(rows), columns=["ticker", "ms", "p", "c", "ty"])
    df = df[(df.ms > 0) & (df.c > 0) & (df.p > 0) & (df.p < 1)]
    df["t"] = df.ms / 1000.0
    return df.sort_values(["ticker", "t"], kind="mergesort").reset_index(drop=True)


def _cat(codes: np.ndarray, labels: List[str]) -> pd.Categorical:
    return pd.Categorical.from_codes(codes.astype(np.int8), categories=labels)


def _map_cat(s: pd.Series, mapping: Dict) -> pd.Series:
    """Map a (categorical) column through a dict and keep it categorical: one string per category,
    never one per print (a busy day is millions of prints)."""
    if not isinstance(s.dtype, pd.CategoricalDtype):
        s = s.astype("category")
    cats = s.cat.categories
    new = pd.Series([mapping.get(c) for c in cats], index=range(len(cats)), dtype=object)
    codes = s.cat.codes.values
    vals = pd.Categorical(new.values)
    out_codes = np.where(codes >= 0, vals.codes[np.clip(codes, 0, None)] if len(cats) else -1, -1)
    return pd.Series(pd.Categorical.from_codes(out_codes, categories=vals.categories), index=s.index)


def add_state(df: pd.DataFrame, event_of: Dict[str, str]) -> pd.DataFrame:
    """Ex-ante state flags for every print (needs the whole tape day, sorted by ticker then time)."""
    df = df.copy()
    df["event"] = _map_cat(df.ticker, event_of)
    df = df[df.event.notna()].reset_index(drop=True)
    # move: price JUMP_S seconds earlier in the same market (last print at or before t - JUMP_S)
    prev_p = np.full(len(df), np.nan)
    trig_t = {}
    tv, pv = df.t.values, df.p.values
    for tk, idx in df.groupby("ticker", sort=False, observed=True).indices.items():
        t = tv[idx]
        p = pv[idx]
        j = np.searchsorted(t, t - JUMP_S, side="right") - 1
        ok = j >= 0
        prev_p[idx[ok]] = p[j[ok]]
        # mention-style trigger: first print >= 90c right after a print < 70c
        hit = np.nonzero((p[1:] >= TRIG_HI) & (p[:-1] < TRIG_LO))[0]
        if len(hit):
            ev = event_of.get(tk)
            ts = t[hit[0] + 1]
            if ev is not None and (ev not in trig_t or ts < trig_t[ev]):
                trig_t[ev] = ts
    move = pv - prev_p
    ty = df.ty.values == 1
    toward = np.where(ty, move, -move)  # taker's direction: +move for a YES buyer
    flat = np.isnan(move) | (np.abs(move) < JUMP_C)
    df["move"] = _cat(np.where(flat, 0, np.where(toward > 0, 1, 2)), ["flat", "chase", "fade"])
    trig = np.array([trig_t.get(e, np.inf) for e in df.event.cat.categories], dtype=float)
    ev_trig = trig[df.event.cat.codes.values] if len(trig) else np.full(len(df), np.inf)
    df["live"] = _cat((tv > ev_trig).astype(int), ["pre", "live"])
    return df


def level_cleared(df: pd.DataFrame, window: float = FILL_W) -> np.ndarray:
    """True where the print's price level was cleared: the next print in the same market on the same
    taker side at a different price comes within `window` seconds and is beyond this one (higher YES
    price after a YES taker, lower after a NO taker). An order at the back of that level filled."""
    if df.empty:
        return np.zeros(0, dtype=bool)
    tk = df.ticker.cat.codes.values if isinstance(df.ticker.dtype, pd.CategoricalDtype) else pd.factorize(df.ticker)[0]
    o = np.lexsort((df.t.values, df.ty.values, tk))
    tk, ty, p, t = tk[o], df.ty.values[o], df.p.values[o], df.t.values[o]
    new_grp = np.r_[True, (tk[1:] != tk[:-1]) | (ty[1:] != ty[:-1])]
    new_run = new_grp | np.r_[True, p[1:] != p[:-1]]
    run = np.cumsum(new_run) - 1
    starts = np.nonzero(new_run)[0]
    grp = (np.cumsum(new_grp) - 1)[starts]
    same_next = np.r_[grp[1:] == grp[:-1], False][run]
    p_next = np.r_[p[starts][1:], np.nan][run]
    t_next = np.r_[t[starts][1:], np.nan][run]
    with np.errstate(invalid="ignore"):
        hit = same_next & np.where(ty == 1, p_next > p, p_next < p) & ((t_next - t) <= window)
    out = np.zeros(len(df), dtype=bool)
    out[o] = hit
    return out


def cells_for_tape(df: pd.DataFrame, markets: Dict[str, Dict], category_of: Dict[str, str],
                   dims: Sequence[str] = CELL_DIMS) -> Tuple[pd.DataFrame, List[str]]:
    """Per (event, cell) sums for prints whose market has settled, cells keyed by `dims` (CELL_DIMS or
    EXTRA_DIMS). Returns (cells, unsettled tickers)."""
    y = {tk: result_value(m) for tk, m in markets.items()}
    opened = {tk: _ts(m.get("open_time")) for tk, m in markets.items()}
    close = {tk: _ts(m.get("close_time")) for tk, m in markets.items()}
    anchor = {tk: ex_ante_end(m) for tk, m in markets.items()}
    df = df.copy()
    if not isinstance(df.ticker.dtype, pd.CategoricalDtype):
        df["ticker"] = df.ticker.astype("category")
    cats = df.ticker.cat.categories
    codes = df.ticker.cat.codes.values

    def per_ticker(mapping: Dict) -> np.ndarray:
        arr = np.array([np.nan if mapping.get(c) is None else mapping[c] for c in cats], dtype=float)
        return arr[codes] if len(arr) else np.full(len(df), np.nan)

    df["y"] = per_ticker(y)
    unsettled = sorted(set(df.ticker[np.isnan(df.y.values)].astype(str)))
    df["close"] = per_ticker(close)
    df["anchor"] = per_ticker(anchor)
    df["opened"] = per_ticker(opened)
    df = df[~np.isnan(df.y.values) & ~np.isnan(df.close.values) & (df.t.values <= df.close.values)]
    if df.empty:
        return pd.DataFrame(), unsettled
    ev_cats = df.event.cat.categories
    df["series"] = _map_cat(df.event, {e: e.split("-")[0] for e in ev_cats})
    df["category"] = _map_cat(df.series, {s_: (category_of.get(s_) or "Unknown") for s_ in df.series.cat.categories})
    ty = df.ty.values == 1
    p = df.p.values
    tcost = np.where(ty, p, 1.0 - p)
    tpay = np.where(ty, df.y.values, 1.0 - df.y.values)
    c = df.c.values
    anc = df.anchor.values   # NaN (no ex-ante end) -> no ttc -> the print is left out
    df["side"] = _cat(ty.astype(int), ["no", "yes"])
    df["band"] = pd.cut(tcost, BANDS, labels=BAND_LABELS, right=False)
    df["ttc"] = pd.cut((anc - df.t.values) / 3600.0, TTC, labels=TTC_LABELS, right=False)
    df["size"] = _cat((c > SMALL).astype(int), ["small", "large"])
    age_h = (df.t.values - df.opened.values) / 3600.0
    df["age"] = pd.cut(np.where(np.isnan(age_h), 1e9, age_h), AGE, labels=AGE_LABELS, right=False)
    hour = ((df.t.values // 3600) % 24).astype(int)
    df["sess"] = _cat(((hour >= NIGHT_UTC[0]) & (hour < NIGHT_UTC[1])).astype(int), ["day", "night"])
    # back-of-queue, size-capped fills: one QTY order per market x taker side x band x ttc, filled by
    # the first QTY contracts of cleared levels in time order (df is sorted by ticker, then time)
    clr = level_cleared(df)
    cc = np.where(clr, c, 0.0)
    grp = [df.ticker, df.side, df.band, df.ttc]
    cum = np.nan_to_num(pd.Series(cc, index=df.index).groupby(grp, observed=True, sort=False, dropna=False).cumsum().values)
    fill = np.minimum(cum, QTY) - np.minimum(cum - cc, QTY)
    first = (fill > 0) & ((cum - cc) == 0)
    df["n"] = fill
    df["g"] = (tcost - tpay) * fill
    df["fee"] = small_size_fee(p) * fill
    df["mk"] = first.astype(np.int32)
    df["mw"] = np.where(first, tpay, 0.0)
    df["mp"] = np.where(first, tcost, 0.0)
    df["mp2"] = np.where(first, tcost * tcost, 0.0)
    df["nv"] = c
    df["gv"] = (tcost - tpay) * c
    df["k"] = 1
    df["t0"] = df.t
    keys = ["category", "series", "event"] + list(dims)
    out = df.groupby(keys, observed=True, sort=False).agg(
        n=("n", "sum"), g=("g", "sum"), fee=("fee", "sum"), mk=("mk", "sum"), mw=("mw", "sum"), mp=("mp", "sum"),
        mp2=("mp2", "sum"), nv=("nv", "sum"), gv=("gv", "sum"), k=("k", "sum"), t0=("t0", "min")
    ).reset_index()
    for k in keys:
        out[k] = out[k].astype(str).astype("category")
    return out, unsettled


def _stats(g: pd.DataFrame) -> Dict:
    """Event-clustered ratio stats; g has one row per event with n and net."""
    n = g.n.values
    net = g.net.values
    k = len(g)
    q = n.sum()
    if k < 2 or q <= 0:
        return dict(events=k, contracts=float(q), c=float("nan"), t=float("nan"))
    m = net.sum() / q
    r = net - m * n
    se = math.sqrt((r * r).sum() * k / (k - 1)) / q
    return dict(events=k, contracts=float(q), c=100 * m, t=(m / se) if se > 0 else float("inf"), usd=float(net.sum()))


def spec_id(level: str, key: str, dims: Sequence[str], vals: Sequence[str]) -> str:
    s = json.dumps([level, key, list(dims), list(vals)])
    return hashlib.sha1(s.encode()).hexdigest()[:12]


def _norm_sf(t: float) -> float:
    return 0.5 * math.erfc(t / math.sqrt(2)) if np.isfinite(t) else 0.0


def _agg_stats(ev: pd.DataFrame, keys: List[str]) -> pd.DataFrame:
    """Vectorised event-clustered stats per group of event rows (n, net per event)."""
    ev = ev.assign(nn=ev.n * ev.n, ss=ev.net * ev.net, ns=ev.n * ev.net, one=1)
    a = ev.groupby(keys, observed=True).agg(events=("one", "sum"), q=("n", "sum"), s=("net", "sum"),
                                            nn=("nn", "sum"), ss=("ss", "sum"), ns=("ns", "sum"), g=("g", "sum"))
    m = a.s / a.q.where(a.q > 0)
    rss = (a.ss - 2 * m * a.ns + m * m * a.nn).clip(lower=0)
    k = a.events
    se = np.sqrt(rss * k / (k - 1).where(k > 1)) / a.q.where(a.q > 0)
    return pd.DataFrame({"events": k, "contracts": a.q, "c": 100 * m, "t": m / se.where(se > 0), "usd": a.s, "g": a.g})


def tail_z(wins, priced, priced_sq):
    """One-sided binomial z of taker wins against what the prices implied, per filled market
    (continuity-corrected toward 0). Negative = takers won less than priced = the maker's edge."""
    wins, priced, priced_sq = (np.asarray(x, dtype=float) for x in (wins, priced, priced_sq))
    var = np.clip(priced - priced_sq, 1e-9, None)
    diff = wins - priced
    return np.sign(diff) * np.maximum(np.abs(diff) - 0.5, 0.0) / np.sqrt(var)


def judge_events(events, t):
    """Forward events needed to see HALF the discovery effect (decay haircut) at 80% power, one-sided
    5%: with per-event sd sigma = se * sqrt(k) and se = effect / t, n = (z * sigma / (effect / 2))^2
    = 4 z^2 k / t^2. Never fewer than FORWARD_JUDGE_EVENTS, never more than MAX_JUDGE_EVENTS."""
    k = np.asarray(events, dtype=float)
    tt = np.asarray(t, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        n = np.where(tt > 0, np.ceil(4 * POWER_Z ** 2 * k / (tt * tt)), MAX_JUDGE_EVENTS)
    return np.clip(np.nan_to_num(n, nan=MAX_JUDGE_EVENTS), FORWARD_JUDGE_EVENTS, MAX_JUDGE_EVENTS).astype(int)


def scan(cells: pd.DataFrame, holdout_from: float, improve_c: float = IMPROVE_C,
         views: Sequence[Tuple[str, Tuple[str, ...]]] = VIEWS, flag: bool = True) -> pd.DataFrame:
    """Every view x group x cell with discovery and holdout stats, BH q values, and the lead flag."""
    cells = cells.copy()
    cells["net"] = cells.g - cells.fee - improve_c * cells.n
    # one first-seen time per event, so an event is wholly discovery or wholly holdout
    first = cells.groupby("event", observed=True).t0.min()
    cells["hold"] = cells.event.map(first).astype(float).values >= holdout_from
    out = []
    for level, dims in views:
        keys = [level] + list(dims)
        ev = cells.groupby(keys + ["hold", "event"], observed=True).agg(
            n=("n", "sum"), net=("net", "sum"), g=("g", "sum"), mk=("mk", "sum"), mw=("mw", "sum"),
            mp=("mp", "sum"), mp2=("mp2", "sum"), nv=("nv", "sum"), gv=("gv", "sum")).reset_index()
        ev = ev[ev.n > 0]   # an event counts only where our capped order would have filled
        for k in keys:  # plain strings: reindexing a categorical MultiIndex against another breaks
            ev[k] = ev[k].astype(str)
        d = _agg_stats(ev[~ev.hold], keys)
        d = d[d.events >= MIN_EV_DISC]
        if d.empty:
            continue
        h = _agg_stats(ev[ev.hold], keys).reindex(d.index)
        allg = _agg_stats(ev, keys).reindex(d.index)
        tail = ev[~ev.hold].groupby(keys, observed=True)[["mk", "mw", "mp", "mp2", "nv", "gv"]].sum().reindex(d.index)
        r = pd.DataFrame({
            "level": level, "dims": "/".join(dims),
            "d_events": d.events, "d_contracts": d.contracts, "d_c": d.c, "d_t": d.t,
            "d_markets": tail.mk, "d_taker_wins": tail.mw, "d_priced_wins": tail.mp,
            "d_tail_z": tail_z(tail.mw, tail.mp, tail.mp2),
            "d_volume_c": 100 * tail.gv / tail.nv.where(tail.nv > 0),
            "h_events": h.events.fillna(0), "h_contracts": h.contracts.fillna(0), "h_c": h.c, "h_t": h.t,
            "gross_c": 100 * allg.g / allg.contracts,
            "judge_at": judge_events(d.events, d.t),
        }).reset_index()
        r["group"] = r[level].astype(str)
        r["cell"] = r[list(dims)].astype(str).agg("/".join, axis=1)
        out.append(r[["level", "group", "dims", "cell", "d_events", "d_contracts", "d_c", "d_t", "d_markets",
                      "d_taker_wins", "d_priced_wins", "d_tail_z", "d_volume_c", "h_events", "h_contracts", "h_c",
                      "h_t", "gross_c", "judge_at"]])
    if not out:
        return pd.DataFrame()
    R = pd.concat(out, ignore_index=True)
    R["id"] = [spec_id(a, b, c.split("/"), e.split("/")) for a, b, c, e in zip(R.level, R.group, R.dims, R.cell)]
    return flag_leads(R) if flag else R


def flag_leads(R: pd.DataFrame) -> pd.DataFrame:
    """BH q over EVERY tested cell in R (pass all tables' boards at once) and the lead flag."""
    if R.empty:
        return R
    R = R.copy()
    R["p"] = [_norm_sf(t) for t in R.d_t.fillna(0)]
    R = R.sort_values("p").reset_index(drop=True)
    m = len(R)
    R["q"] = np.minimum.accumulate((R.p * m / (np.arange(m) + 1))[::-1])[::-1].clip(upper=1.0)
    R["lead"] = ((R.d_c > 0) & (R.q <= FDR) & (R.d_tail_z <= -TAIL_Z) & (R.h_events >= MIN_EV_HOLD) & (R.h_c > 0)
                 & (R.h_t >= HOLD_T))
    return R.sort_values(["lead", "d_t"], ascending=[False, False]).reset_index(drop=True)


def cell_mask(cells: pd.DataFrame, lead: Dict) -> pd.Series:
    dims = lead["dims"].split("/")
    vals = lead["cell"].split("/")
    m = cells[lead["level"]] == lead["group"]
    for d, v in zip(dims, vals):
        m &= cells[d].astype(str) == v
    return m


def forward(cells: pd.DataFrame, lead: Dict, improve_c: float = IMPROVE_C) -> Dict:
    """The frozen lead's cell on events first seen after it was frozen; one judgment at the target."""
    first = cells.groupby("event", observed=True).t0.min()
    sel = cells[cell_mask(cells, lead)].copy()
    sel = sel[sel.event.map(first).astype(float).values >= lead["frozen_ts"]]
    sel["net"] = sel.g - sel.fee - improve_c * sel.n
    ev = sel.groupby("event", observed=True).agg(n=("n", "sum"), net=("net", "sum"), mw=("mw", "sum"),
                                                 mp=("mp", "sum")).reset_index()
    ev = ev[ev.n > 0]
    s = _stats(ev) if len(ev) else dict(events=0, contracts=0.0, c=float("nan"), t=float("nan"))
    s.update(taker_wins=float(ev.mw.sum()), priced_wins=float(ev.mp.sum()))
    judge_at = int(lead.get("judge_at") or FORWARD_JUDGE_EVENTS)
    s["judge_at"] = judge_at
    if s["events"] < judge_at:
        s["verdict"] = "accumulating"
    else:
        s["verdict"] = "pass" if (s["c"] > 0 and _norm_sf(s["t"]) < ALPHA) else "fail"
    return s


def records(df: pd.DataFrame) -> List[Dict]:
    out = []
    for r in df.to_dict("records"):
        r = {k: (v.item() if isinstance(v, np.generic) else v) for k, v in r.items()}
        out.append({k: (None if isinstance(v, float) and not np.isfinite(v) else (round(v, 4) if isinstance(v, float) else v)) for k, v in r.items()})
    return out
