// The UI suites' clock, pinned to 12:00 UTC of the real day, still running in real time.
//
// The page code words a time by the day it falls on ("today, 14:05", "tomorrow, 00:00", "Dec 4, 00:00") and redraws a
// figure whose words change at midnight. The suites build fixtures from "now" (a close three minutes out, a mark ten
// minutes old), so a run in the last minutes before 00:00 UTC drew dates the checks did not expect: 5 to 9 failures
// on CI from 23:57Z (2026-12-03), none at 00:01Z, which held batch deploys. Pinning the hour keeps every fixture
// inside one day. Both realms read it: this test process (fixtures) and each page's vm context (CONTEXT_CLOCK,
// run first in the harness), so the page and the fixture agree to the millisecond, and the harness's shiftClock still
// moves the page's Date.now (and with it `new Date()`).
//
// TAU_TEST_REAL_CLOCK=1 runs on the real clock, to reproduce a time-of-day bug on purpose.
const Real = Date;
const day = new Real();
const PIN = Real.UTC(day.getUTCFullYear(), day.getUTCMonth(), day.getUTCDate(), 12, 0, 0);
export const OFFSET_MS = process.env.TAU_TEST_REAL_CLOCK === '1' ? 0 : PIN - Real.now();

const source = (offset) => `{
  const Real = Date;
  const OFFSET = ${offset};
  class PinnedDate extends Real {
    constructor(...args) { if (args.length) super(...args); else super(PinnedDate.now()); }
    static now() { return Real.now() + OFFSET; }
  }
  globalThis.Date = PinnedDate;
}`;

export const CONTEXT_CLOCK = source(OFFSET_MS);
if (OFFSET_MS) (0, eval)(source(OFFSET_MS));
