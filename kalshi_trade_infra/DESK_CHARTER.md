# Desk charter

This is how the prop desk decides what to test, how it measures, and when it kills a test.
Written 2026-12-04 after a self-review that Todd asked for. The desk runs from `app/desk_run.py`,
which does the scan, the frozen leads and the book. Every rule below is enforced in code where it can be.

## What the review found

Five weeks, about 15 edge hunts, $0 of edge proven at power. The evidence:

| Flaw | What it cost | Evidence |
|---|---|---|
| **Wrong unit.** The desk counted every contract of every print as its own fill. | Leads that were really a few huge-volume markets. | Across the tape, 5-20c late longshots made **+2.2c** per contract weighted by volume. In the same cells and days, a 3-contract order filled at the back of the queue made **-2.3c**. Sports went from +4.8c to -1.1c, and weather from +1.4c to -2.0c. |
| **A look-ahead came back.** The fix in #839 was missed: a settled match's `close_time` is when it actually ended. | All 24 frozen desk leads ("<15m" tennis, CS2 and weather longshots). Every one had a t-stat of 20-56 and almost no losses. | In "<15m" takers won **0 of 130** markets, against 9 that the prices implied. In "1-4h" they won **21 against 7**: the mirror image, which is the signature of a leak. Once fixed, the scan finds **1 lead in 9,309 cells**. |
| **Underpowered verdicts.** | Kill and pass calls that a coin flip could make. | The live mention pilot is at +5.65c per contract with t 1.2 on 22 events. Telling a true +4c from 0 at 80% power takes **~185 events**, about 4 months at its pace. The 30-event kill rule is only a safety stop. |
| **Wrong arena.** | About a month on BTC, Kalshi's most efficient, latency-bound market. | Every BTC family is dead: taker, stat arb, quoting at 24ms, the 99c bid (forward -0.4c on 2,618 fills). |
| **Breadth over depth.** | About 15 hunts, each killed within hours, and none taken to power. | See the DEAD list in `app/services/desk_book.py`. |

LLM idea generation is already at its floor. The autopilot's research spend was **$0 over the last 30 days**, after
about $200/day in late October produced 0 gated ideas. It stays off.

## Rules

1. **Two arenas at a time, four weeks minimum.** An arena is dropped early only by a pre-registered kill
   rule, never by impatience. The arenas now are:
   - **A. Mention markets: YES seller (live).** This is the only live edge, and it is positive but underpowered.
   - **B. Retail longshot bias in long-tail markets.** Politics 10-20c is the one scan survivor, and the
     60-day tape backfill feeds it more history.
   - BTC is closed.
2. **Measure in the unit we trade.**
   - Fills are size-capped: one 3-contract order per market, taker side, band and time to close.
   - Fills are at the back of the queue: a print fills us only when its price level was cleared within 60s.
   - Net is after the small-size maker fee. There is no price improvement.
   - The all-volume number is shown, never used.
3. **Power before the test.**
   - Every frozen lead stores `judge_at`, the forward events needed to see **half** its discovery effect at
     80% power, one-sided 5% (`desk_scan.judge_events`). It is never below 60.
   - One look, at `judge_at`, then pass or fail.
   - Live pilots report the events a +4c edge needs (`events_for_4c`).
4. **Count losses, not only t.**
   - A short-longshot payoff has a clustered t that looks huge until the first loss.
   - A lead also needs takers to have won fewer markets than the prices implied (tail z ≤ -1.645).
5. **Treat it as a leak until proven otherwise.** Any of these is treated as a bug until its time anchor is
   shown to be ex-ante:
   - a t above 10;
   - near-zero losses;
   - an edge confined to the last minutes before an end;
   - a mirror-image cell nearby.

   The proof is a field a trader could see at print time, or a live snapshot.
   - Settled-market fields are suspect by default: `close_time` and `result`.
   - Scheduled fields are fine: `expected_expiration_time`, and `close_time` when `can_close_early` is false.
6. **Decay from rolling windows.** Discovery and holdout are separate weeks, at least two weeks apart. The desk
   sizes on the holdout effect halved, not the full-sample one. For mentions: +20c in H1, +4c recently.
7. **Mechanism first.** Every lead names who loses and why they keep losing. The scan only says *where* to look.
8. **Live money tests execution, paper tests edge.**
   - With about $38, a live pilot can prove fills, queue position and cancels, never P&L.
   - P&L verdicts come from the tape or paper at power.
   - A new live strategy, a limit raise or a deletion still needs Todd's card.
9. **Spend on data, not ideas.**
   - The 60-day full-tape backfill is the desk's main asset (polite 3 req/s on the collector, newest first).
   - Paid LLM idea generation stays at $0 until a lead passes a forward test.

## Book on 2026-12-04, after applying the rules

| Strategy | Stage | Verdict under the charter |
|---|---|---|
| Mention YES seller, live | live | **Keep, arena A.** +5.65c per contract, t 1.2, on 22 events. Needs ~185 events for a verdict. The 30-event stop stays. |
| Mention YES seller at Q=100, forward | paper | **Keep to its one look at 120 events.** It is at -3.9c, t -1.1, on 44 events. |
| Politics 10-20c longshot seller (scan v2) | lead | **Frozen, arena B.** Discovery +7.0c, 37 events, takers won 7 against 14.7 priced. Holdout +6.5c, t 1.9, 16 events. Judged once at 87 events. |
| 24 desk v1 leads | lead | **Retired.** They came from the leak and the volume weighting (DEAD list). |
| BTC 99c favorite bid | paper | **Stop.** Its forward FAILED at 2,618 fills; the book now reads "FAIL" correctly. |
| Implication-lag catcher | paper | **Keep to its rule.** 8 triggers, 0 fillable. It retires at 15 with none fillable. |
| BTC maker r5.1 | stopped | **Stays stopped** (arena closed). |
