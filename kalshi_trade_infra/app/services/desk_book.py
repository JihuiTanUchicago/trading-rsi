"""The prop desk's book: every strategy we run (live or paper), its pre-registered kill or judge rule,
and the families already proven dead so nobody re-tests them. Pure functions over the S3 reports
each strategy already writes; app.desk_run reads those reports and the Kalshi account and calls these.

Stages: live (real money), stopped (was live, halted by a rule), paper (forward test on public data,
one pre-registered look), lead (scan found it, frozen, forward accruing), dead.
Actions: keep, stop (a kill rule fired), judge (the one look is due), escalate (passed: needs Todd's
card before any real money), retire (paper test that can no longer produce an answer), park (a lead
whose one look is too far away to wait on; still judged if its events come back).
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional

START_USD = 50.74          # Todd's Kalshi balance when live trading started (2026-11-13)
MENTION_FILTER_FROM = "2026-11-18T22:25:00Z"   # drop filter (#866) went live; the live kill rule counts from here
MENTION_KILL_AT_EVENTS = 30
POWER_Z = 1.645 + 0.842    # one-sided 5% test at 80% power (DESK_CHARTER.md rule 3)

STRATEGIES: List[Dict] = [
    dict(id="mention-yes-seller-live", stage="live", report="research-watch/mention-pilot/latest.json",
         what="Sell YES (rest NO) at 15-65c on not-yet-said words once a mention event is live; 3 contracts/word, $25 loss stop, drop filter since 11-18.",
         rule="Stop for good if c/contract on events opened since the 11-18 drop filter is below 0 at %d settled events (pre-registered 2026-11-18)." % MENTION_KILL_AT_EVENTS),
    dict(id="btc-maker-r5.1-live", stage="stopped", report="research-watch/btc-maker-pilot/latest.json",
         what="BTC KXBTC r5.1 quoting at size 3 on the crypto shard.",
         rule="Stopped by its $10 loss stop 2026-11-25 (cancel-routing bug, fixed #881). Resume only on Todd's card, and only once the size-10 paper track has t > 2."),
    dict(id="mention-yes-seller-q100-forward", stage="paper", report="research-watch/mention-maker/latest.json",
         what="The frozen 11-11 rule at 100 contracts/word on every live mention event (public prints).",
         rule="One look at 120 events: pass = c/contract > 0 with one-sided p < 0.05."),
    dict(id="implication-lag-catcher", stage="paper", report="research-watch/implication/latest.json",
         what="Buy logically implied siblings after a news market prints >= 90c (paper).",
         rule="One look at 15 settled triggers, kill below +5c/contract. Desk rule: retire if 15 triggers produced no fillable paper trade."),
    dict(id="btc-99c-favorite-bid", stage="paper", report="research-watch/favorite-bid/latest.json",
         what="Bid 99c on the KXBTC15M favorite in the last 7 minutes.",
         rule="One look at 2,600 fills: pass = loss rate below break-even with p < 0.05."),
]

# Families already tested to death (memory files named in brackets). The desk never re-runs these.
DEAD: List[Dict] = [
    dict(family="BTC taker (all 2 markets, ~450 LLM ideas)", why="no edge even gross; 0 gated after #420", ref="research-capability-audit"),
    dict(family="BTC stat arb / momentum / rotation", why="all negative after costs, PM-quiet lead died on replay", ref="btc-statarb-momentum"),
    dict(family="BTC continuous quoting at our latency", why="every policy loses at reachable speed (24ms vs front of queue)", ref="btc-maker-latency"),
    dict(family="BTC 99c/97c favorite bid", why="forward -0.3c/contract at 2,537 fills", ref="btc-favorite-bid"),
    dict(family="Long-dated BTC vs Deribit barrier fair", why="monthlies fair, yearlies too few dates", ref="long-dated-btc-mispricing"),
    dict(family="Weather and sports maker (candle scan)", why="weather-low holdout -1.1c, pooled sports -1 to -4c", ref="strategy-generation-bottleneck"),
    dict(family="Riskless sets / parlay arb", why="true exclusive sets consistent; parlays priced ~product of legs", ref="strategy-generation-bottleneck"),
    dict(family="News surge chasing / fading", why="2,041 surges: -1.8c to -3c at every lag", ref="nvidia-ceo-surge-postmortem"),
    dict(family="Mention pricing by track record or LLM", why="track record Brier worse than price; all 4 taker rules lose", ref="mention-markets"),
    dict(family="LIP rewards on FX / commodities", why="adverse selection 5-10x the reward", ref="kalshi-liquidity-rewards"),
    dict(family="Mention YES seller split by earnings vs speech", why="2026 history: earnings +7c vs speech +10c at Q=3, the forward split was noise", ref="desk 2026-12-03"),
    dict(family="Copy the last Kalshi taker (every category, first print per market x side x band x ttc)", why="loses 1-5c/contract after fee + 1c everywhere on 10 tape days (sports -3.2c t -77): takers are not informed on average", ref="desk 2026-12-06"),
    dict(family="Polymarket price as fair value for Kalshi NBA/NHL/NFL games (taker)", why="259 games, 7M prints: Kalshi predicts better than Polymarket's 1-min history (Brier .217 vs .224); trading toward PM loses 2-5c at every threshold", ref="desk 2026-12-06"),
    dict(family="Politics longshot YES seller (v2 lead: maker sells YES at 10-20c, back of queue)", why="Discovery Oct 27-Nov 21 +7.9c/contract t 3.8 (36 events); the 20-day re-scan through Dec 5 gives +0.9c t 0.4 on 74 later events. A scatter of one-off markets (Trump approval, Truth Social counts, backers, shipping lanes), no series repeats enough to forward-test", ref="desk 2026-12-08"),
    dict(family="Retail longshot seller outside Politics, back of queue: by event breadth (1 to 25+ markets), structure (single, ladder, bracket, categorical) and horizon", why="18 tape days (Oct 27-Nov 2, Nov 24-Dec 4), both taker sides, 0-35c: -0.4 to -2c/contract in every cell once the Nov 3 midterm night is out. A back-of-queue order only fills when the level is swept, and sweeps are informed", ref="arena-b-longshot"),
    dict(family="Front-of-queue longshot maker: quote 1c better and pay it (also spread >= 2c only, and fresh markets < 1h where we would set the level)", why="the bias in the 3-contract unit is 0-1.3c gross, under the 1c tick. 1c-better quotes lose 0.2-2c in nearly every cell; with the spread filter 13 of 11,117 cells pass, all scattered (hourly temp longshots +3.8c in Miami/NYC, -1 to -1.6c in Chicago/LA) or leak-flagged (t > 10, near-zero losses). Fresh markets: +0.1-0.4c gross", ref="arena-b-longshot"),
    dict(family="Taker buying the favorite against retail longshots (65-100c, both sides, any horizon)", why="-1.5 to -5c/contract after the taker fee in every band and horizon on 18 tape days", ref="arena-b-longshot"),
    dict(family="Kalshi vs Polymarket on the same proposition (politics, world, culture, where Polymarket is bigger): follow a Polymarket jump on Kalshi, or trade Kalshi toward Polymarket's level", why="42 text-matched pairs (Nov 3 Senate/governor, Taiwan/Toronto/Quito mayors, measles, Hegseth, aliens), 57k Polymarket prints, 18 Kalshi tape days. After a 3c+ Polymarket jump Kalshi drifts +2.6c in 15 min and +4c in 60, but a taker 1 min later nets +1.1c/contract (t 0.9, 167 events, ~$0.3/day at 3) after 1c + fee; Kalshi leads about as often. Level gaps held to settlement: -5 to +18c by pair, t -0.9 to 1.9, no monotone pattern", ref="xvenue-leadlag"),
    dict(family="Decided-but-cheap: taker buys the 80-99c favorite late in a market's life (every category), timed by the scheduled end", why="20 tape days, 1.06M market x band x timing units: before the scheduled end -0.4 to -5c (t -5 to -15), 0-3h after it ~0 (Sports -1.2 to 0c). The hindsight bound (last 1-5 min before the final print, +0.6 to +3.8c, ~$1.3k/day) is 95% sports end-of-game and needs a live score feed plus a latency race; non-sports < $30/day even with perfect information", ref="decided-markets"),
    dict(family="Weather highs/lows: NWS NBM forecast (+ trailing bias) blended with the Kalshi mid (taker, 47 city series)", why="13.4k events Oct 2025-Dec 2026, walk-forward by month: the forecast adds <= 0.0002 Brier to the mid at every frame (coef 0.03-0.16). Best frame (highs, D-1 10h) +4.8c in Feb decayed to ~0 from July and -1.7c in Nov; lows lose 1.6-2.6c. The market prices the NBM", ref="desk-arenas-dec06"),
    dict(family="Sports player props maker (123 NBA/NFL/NHL prop series, own BH family, back of queue, 3 contracts)", why="18 tape days, 787 cells: 0 leads; pooled -1.6 to -4.2c/contract in every side x band, live -3.0c, pre-game -2.0c. Prop takers are informed", ref="desk-arenas-dec06"),
    dict(family="Econ ladders: sell YES favorites at 65-90c (maker, back of queue, 3 contracts)", why="discovery CPI x4 + payrolls + U3, 48 release days: +13.8c t 2.8 by release date. Pre-registered holdout on other econ series failed: Fed rate ladder and Fed decision -12.5c t -4.7 (15 days); desk tape non-discovery econ -8.9c t -3.8 (gas/diesel ladders -10c). A CPI/jobs-only version would need 6+ months of releases to confirm: parked", ref="desk-arenas-dec06"),
    dict(family="Daily AAA gas price ladder: AR(1) momentum on settled prints (+ blend with the mid, taker)", why="246 daily events: the market's implied median misses by 0.58c vs 1.18c for the momentum model (the market sees live station data); blend coef on the model ~0, taker results t <= 2 among 12 tests", ref="desk-arenas-dec06"),
    dict(family="Hourly temperature (KXTEMP*H) from airport ASOS readings", why="settles on a Weather Company value 2-3F below the airport METAR (the :51 reading agrees with results 66-76%); prices already track it (Brier .047-.068 in the last 40 min). No public feed of the settle source", ref="desk-arenas-dec06"),
    dict(family="OpenRouter weekly lab-share markets (KXANTH/GOOG/OPEN/DEEPSHARE): last week's settled value vs this week's prices (taker, 3 contracts, edge > 10c)", why="59 lab-weeks since Aug: +1.5c/contract, t 0.6 by event (Anthropic -2.5c, DeepSeek -3.3c). The settle metric tracks OpenRouter's request share with an unknown filter, and prices reach 99c days before the close, so the market follows the public partial week", ref="openrouter-markets"),
    dict(family="Trump Truth Social post-count markets (KXTRUTHSOCIALD daily, KXTRUTHSOCIAL weekly) vs the Roll Call factbase count they settle on", why="Roll Call post times rebuild 22/23 settles. Nowcast (count so far + gamma-Poisson pace, 10-min lag) is worse than the price (daily Brier .177 vs .097, weekly .085 vs .087); taker edge > 10c -0.3c/contract on 23 events. Decided legs are bought within 1 min of the deciding post (after 3 min: 1 leg in 20 days), so the market reads Truth Social directly, which is behind a Cloudflare challenge for us", ref="settle-watch"),
    dict(family="Desk v1 leads: in-play late longshots (24 frozen 12-03/04, tennis/CS2/weather)", why="two scanner bugs, not an edge: all-volume weighting (at a 3-contract cap all-tape 5-20c late longshots go +2.2c -> -2.3c) and the #839 look-ahead again (a finished match's real close used as its end). Fixed, 10 tape days give 1 lead in 9,309 cells; ledger kept as leads.json, never read", ref="DESK_CHARTER.md"),
]


def _f(x, default=None) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def account_values(balance: Dict) -> Dict:
    """Kalshi /portfolio/balance -> cash, positions and total in dollars, plus cash by shard."""
    cash = _f(balance.get("balance_dollars"))
    if cash is None and balance.get("balance") is not None:
        cash = _f(balance["balance"], 0.0) / 100.0
    pos = _f(balance.get("portfolio_value_dollars"))
    if pos is None and balance.get("portfolio_value") is not None:
        pos = _f(balance["portfolio_value"], 0.0) / 100.0
    shards = {}
    for x in balance.get("balance_breakdown") or []:
        v = _f(x.get("balance_dollars"), _f(x.get("balance")))
        if v is not None:
            shards[str(x.get("exchange_index"))] = round(v, 2)
    total = None if cash is None else round(cash + (pos or 0.0), 2)
    return dict(cash=cash, positions=pos, total=total, shards=shards,
                pnl_since_start=None if total is None else round(total - START_USD, 2), start=START_USD)


def mention_live_tally(events: List[Dict]) -> Dict:
    """events: one row per pilot event opened since the drop filter, with contracts, pnl and done
    (every position closed). The kill rule reads settled events only."""
    done = [e for e in events if e.get("done") and (e.get("contracts") or 0) > 0]
    q = sum(e["contracts"] for e in done)
    pnl = sum(e["pnl"] for e in done)
    out = dict(events=len(done), contracts=round(q, 2), pnl=round(pnl, 2),
               c=round(100 * pnl / q, 2) if q else None, kill_at=MENTION_KILL_AT_EVENTS,
               open_events=sum(1 for e in events if not e.get("done")))
    k = len(done)
    if k >= 2 and q > 0:
        # event-clustered se, and the events a +4c true edge needs to show at 80% power: the 30-event
        # kill rule is a safety stop, not a verdict (charter rule 3)
        m = pnl / q
        rss = sum((e["pnl"] - m * e["contracts"]) ** 2 for e in done)
        se = math.sqrt(rss * k / (k - 1)) / q
        out["t"] = round(m / se, 2) if se > 0 else None
        out["events_for_4c"] = int(math.ceil((POWER_Z * se * math.sqrt(k) / 0.04) ** 2))
    if len(done) < MENTION_KILL_AT_EVENTS:
        out["action"] = "keep"
    else:
        out["action"] = "stop" if (out["c"] is not None and out["c"] < 0) else "keep"
    return out


def evaluate(sid: str, rep: Optional[Dict], extra: Optional[Dict] = None) -> Dict:
    """One strategy row for the book: headline numbers and the action its rule calls for."""
    rep = rep or {}
    extra = extra or {}
    if sid == "mention-yes-seller-live":
        t = extra.get("tally") or {}
        return dict(headline="%s settled events since the filter, %s contracts, %s c/contract (t %s, $%s); a +4c edge needs ~%s events to show; realized all-time $%s" % (
            t.get("events"), t.get("contracts"), t.get("c"), t.get("t"), t.get("pnl"), t.get("events_for_4c"), rep.get("realized_pnl")),
            action=t.get("action", "keep"), halted=rep.get("halted"), open_events=t.get("open_events"))
    if sid == "btc-maker-r5.1-live":
        acc = rep.get("account") or {}
        return dict(headline="stopped=%s, P&L since live $%s" % (rep.get("stopped"), acc.get("pnl_since_live")),
                    action="keep" if rep.get("stopped") else "check")
    if sid == "mention-yes-seller-q100-forward":
        v = rep.get("verdict")
        return dict(headline="%s of %s events, %s c/contract, t %s" % (rep.get("events"), rep.get("judge_at"), rep.get("c"), rep.get("t")),
                    action={"pass": "escalate", "fail": "stop"}.get(v, "keep"), verdict=v)
    if sid == "implication-lag-catcher":
        s = rep.get("summary") or {}
        trig, fills = s.get("triggers") or 0, s.get("triggers_with_fill") or 0
        action = "keep"
        if s.get("verdict") in ("pass",):
            action = "escalate"
        elif s.get("verdict") in ("kill", "fail"):
            action = "stop"
        elif trig >= 15 and fills == 0:
            action = "retire"
        return dict(headline="%s triggers, %s with a fillable paper trade, %s settled, net %s c/contract" % (
            trig, fills, s.get("settled_triggers"), s.get("net_per_contract")), action=action, verdict=s.get("verdict"))
    if sid == "btc-99c-favorite-bid":
        f = rep.get("forward") or {}
        v = str(rep.get("verdict") or "")
        action = "escalate" if v.lower().startswith("pass") else ("stop" if v.lower().startswith("fail") else "keep")
        return dict(headline="%s fills, %s c/contract, t %s (%s)" % (f.get("fills"), round(f.get("mean_c") or 0, 3), round(f.get("t") or 0, 2), v),
                    action=action, verdict=v)
    return dict(headline="", action="keep")


def _r(x, nd: int = 1):
    return None if x is None else round(float(x), nd)


def lead_row(lead: Dict, fwd: Dict, park_after_days: float = 120) -> Dict:
    """A frozen scan lead as a book row; a forward pass escalates to Todd, a fail kills it, and a lead
    whose one look is more than park_after_days away (or that gets no forward events at all after a
    week) is parked: its cell stays frozen and is judged if events come back, but nobody waits on it."""
    action = {"pass": "escalate", "fail": "stop"}.get(fwd.get("verdict"), "keep")
    eta = fwd.get("eta_days", 0)
    if action == "keep" and (eta is None or eta > park_after_days):
        action = "park"
    return dict(id="lead-" + lead["id"], stage="lead", what="%s %s: rest against %s takers (%s)" % (
        lead["level"], lead["group"], lead["cell"], lead["dims"]),
        rule="Forward on events first seen after %s; one look at %s events, pass = c > 0 with p < 0.05." % (
            lead.get("frozen_at"), fwd.get("judge_at")),
        headline="discovery %+.2fc (t %.1f, %d ev, takers won %s of %s priced), holdout %+.2fc (t %.1f); forward %s/%s ev %s c" % (
            lead.get("d_c") or 0, lead.get("d_t") or 0, lead.get("d_events") or 0, _r(lead.get("d_taker_wins")),
            _r(lead.get("d_priced_wins")), lead.get("h_c") or 0, lead.get("h_t") or 0,
            fwd.get("events"), fwd.get("judge_at"), None if fwd.get("c") is None else round(fwd["c"], 2))
        + ("" if fwd.get("eta_days") in (None, 0) else ", look in ~%s days" % fwd["eta_days"]),
        action=action, forward=fwd)


def markdown(book: Dict) -> str:
    """The desk report Todd reads: account first (mark to market), then what to do, then the board."""
    a = book.get("account") or {}
    L = ["# Desk report %s" % book.get("generated_at", ""), ""]
    if a.get("total") is not None:
        L.append("**Kalshi account $%.2f** (cash $%.2f + positions $%.2f), **%+.2f vs the $%.2f start**. Cash by shard: %s." % (
            a["total"], a.get("cash") or 0, a.get("positions") or 0, a.get("pnl_since_start") or 0, a.get("start", START_USD),
            ", ".join("%s: $%.2f" % kv for kv in sorted((a.get("shards") or {}).items()))))
    else:
        L.append("**Kalshi account unreadable this run.**")
    acts = [s for s in book.get("strategies", []) if s.get("action") not in ("keep", "park", None)]
    L += ["", "## Actions", ""]
    L += ["- **%s** %s: %s" % (s["action"].upper(), s["id"], s.get("headline", "")) for s in acts] or ["- none: every rule says keep"]
    L += ["", "## Book", "", "| strategy | stage | now | rule |", "|---|---|---|---|"]
    for s in book.get("strategies", []):
        L.append("| %s | %s | %s | %s |" % (s["id"], s["stage"], s.get("headline", ""), s.get("rule", "")))
    sc = book.get("scan") or {}
    L += ["", "## Scan", "", "%s tape days, %s cells tested, %s leads (holdout from %s)." % (
        sc.get("days"), sc.get("tested"), sc.get("leads"), sc.get("holdout_from"))]
    for r in (sc.get("top") or [])[:15]:
        L.append("- %s %s %s [%s]: disc %+.2fc t %.1f (%d ev; takers won %s vs %s priced; all-volume %s c), hold %s t %s" % (
            r["level"], r["group"], r["cell"], r["dims"], r.get("d_c") or 0, r.get("d_t") or 0, r.get("d_events") or 0,
            _r(r.get("d_taker_wins")), _r(r.get("d_priced_wins")), _r(r.get("d_volume_c"), 2),
            None if r.get("h_c") is None else round(r["h_c"], 2), None if r.get("h_t") is None else round(r["h_t"], 1)))
    ns = book.get("new_series") or {}
    if ns:
        L += ["", "## New series since the last run", ""]
        L += ["- **%s** (%d): %s" % (c, len(v), ", ".join(v[:25]) + (" ..." if len(v) > 25 else ""))
              for c, v in sorted(ns.items(), key=lambda kv: (kv[0] != "Mentions", kv[0]))]
    L += ["", "## Dead (never re-test)", ""] + ["- %s: %s [%s]" % (d["family"], d["why"], d["ref"]) for d in DEAD]
    return "\n".join(L) + "\n"
