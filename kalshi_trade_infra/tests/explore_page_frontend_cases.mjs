// Explore's market page (/explore?m=TICKER) cases, run against each bundle's offline DOM/transport harness:
// what to do next from a market, its name without a raw series key, and a raw-data table that leaves the
// page's own actions within reach on a phone.
import assert from './assert_text.mjs';
import {test} from 'node:test';

const response = (data, status = 200) => ({ok: status < 400, status, json: async () => data});
const flush = () => new Promise(resolve => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 6; i++) await flush(); };

const MARKETS = [{key: 'btc_daily', series: 'KXBTCD', label: 'Bitcoin above a set price at 5pm ET', category: 'Crypto', close_hour_et: 17},
  {key: 'nba_game', series: 'KXNBAGAME', label: 'NBA game winner', category: 'Sports'}];
const page = (over) => ({ticker: 'KXBTCD-26OCT2617-T113499.99', series: 'KXBTCD', title: 'Bitcoin price at 5pm EDT?', sub: '$113,500 or above',
  status: 'active', yes_bid: '0.55', yes_ask: '0.57', last: '0.55', volume_24h: '15234', open_interest: '40211',
  close_time: '2026-10-26T21:00:00Z', as_of: '2026-10-26T11:00:00Z', rules: 'Resolves Yes above 113499.99.', period_min: 1,
  points: Array.from({length: 130}, (_, i) => ({t: 1793012400 + 60 * i, yes: .5, vol: 1})), mine: {open: [], closed: []}, ...over});

export function explorePageCases({name, frontend}) {
  const open = async (payload, narrow = false) => {
    const f = frontend({fetchImpl: (path) => (path.startsWith('/api/explore/market?') ? response(payload) : response({}))});
    if (narrow) f.window.matchMedia = (q) => ({matches: /max-width/.test(q), addEventListener() {}, removeEventListener() {}});
    f.S.me.markets = MARKETS;
    f.location.pathname = '/explore'; f.location.search = '?m=' + encodeURIComponent(payload.ticker);
    await f.viewExplore(); await settle();
    return f;
  };

  test(`${name}: a market Tau researches offers to research it, with the market picked, and to open its strategies`, async () => {
    const f = await open(page({my_markets: ['btc_daily']}));
    const next = f.root.querySelector('.mk-next');
    assert.ok(next, 'the market page says what to do next');
    const links = next.querySelectorAll('a');
    assert.deepEqual(links.map((a) => a.getAttribute('href')), ['/research?new=1&amp;market=btc_daily', '/strategies?market=btc_daily']);
    // Walked 2026-10-30: the button read "Research BTC above $X at 5pm ET", the family label's placeholder. On one
    // contract's page it names that contract's strike as the line under the heading does; "Your … strategies" are the
    // market's, so they keep the family's words. Neither ever says "$X".
    // Both say the market's long name, as the line under the heading and the bell do: "Research BTC $113,500 or above at
    // 5pm ET" sat under "Bitcoin $113,500 or above at 5pm ET" (names walk 2026-11-01).
    assert.deepEqual(links.map((a) => a.textContent), ['Research Bitcoin $113,500 or above at 5pm ET', 'Your Bitcoin above a set price at 5pm ET strategies'],
      'the research button names this contract\u2019s strike, never the placeholder');
    assert.doesNotMatch(next.textContent, /\$[A-Z]\b/, 'no strike placeholder on the market page');
    // What Research leads to, under the buttons (walk 2026-11-01): a newcomer had no way to tell how a market becomes
    // something on paper. A line of its own, so the buttons' row and its links stay as they were.
    const hint = f.root.querySelector('.mk-next-hint');
    assert.ok(hint, 'the market page says what a research session leads to');
    assert.equal(hint.textContent, 'A session writes strategies for this market and tests each on data it never saw. You can put one that passes on paper from its page.');
    assert.equal(hint.querySelectorAll('a').length, 0);
    // "Your … strategies" showed to a reader with none on this market (and opened an empty list): it shows only when the
    // server says they have one there; with none, or that read failed (null), only Research is offered.
    for (const mine of [[], ['nba_game'], null]) {
      const g = await open(page({my_markets: mine}));
      assert.deepEqual(g.root.querySelector('.mk-next').querySelectorAll('a').map((a) => a.getAttribute('href')), ['/research?new=1&amp;market=btc_daily'], String(mine));
      assert.doesNotMatch(g.root.querySelector('.mk-next').textContent, /strategies/);
    }
    // The name line reads the market's name with this contract's strike and its status in words; never the raw series,
    // and never the contract's code (walk 2026-11-01: it ended "Kalshi contract KXBTCD-…").
    // The status follows the close clock (closeClock), so it sits in a data-close span of its own.
    assert.match(f.root.querySelector('.board-title .deck').innerHTML, /^Bitcoin \$113,500 or above at 5pm ET · <span data-close="[^"]+" data-form="status" data-skew="\d+">Open on Kalshi<\/span>$/);
    assert.doesNotMatch(f.root.querySelector('.board-title').textContent, /KX[A-Z0-9]{3,}/);
  });

  test(`${name}: a market Tau doesn't research says so, with no raw series key in its name line`, async () => {
    const f = await open(page({ticker: 'KXFEDDECISION-26DEC-H0', series: 'KXFEDDECISION', title: 'Fed decision in Dec 2026?', sub: 'Hike 0bps'}));
    const next = f.root.querySelector('.mk-next');
    assert.match(next.textContent, /Tau doesn’t research this market, so your strategies can’t trade it\./);
    assert.equal(next.querySelector('a.primary'), null, 'no research button for a market research can’t pick');
    assert.equal(f.root.querySelector('.mk-next-hint'), null, 'no session to lead anywhere on a market Tau doesn’t research');
    assert.match(f.root.querySelector('.board-title .deck').innerHTML, />Open on Kalshi<\/span>$/);
    assert.doesNotMatch(f.root.querySelector('.board-title').textContent, /KXFEDDECISION/);
  });

  test(`${name}: an untitled contract's page is headed by a plain name, and its ticker is nowhere in the heading or the line under it`, async () => {
    const f = await open(page({ticker: 'KXFEDDECISION-26DEC-H0', series: 'KXFEDDECISION', title: '', sub: ''}));
    assert.equal(f.root.querySelector('h1').textContent, 'Kalshi contract', 'never the raw ticker as the heading');
    // It read "Open for trading · KXFEDDECISION-26DEC-H0", then "Open on Kalshi · Kalshi contract KXFEDDECISION-26DEC-H0".
    assert.equal(f.root.querySelector('.board-title .deck').textContent, 'Open on Kalshi');
    assert.doesNotMatch(f.root.querySelector('.board-title').textContent, /KX/);
  });

  test(`${name}: an hourly contract of the 5pm Bitcoin ladder isn't named the 5pm market, and points at the close Tau researches`, async () => {
    const f = await open(page({ticker: 'KXBTCD-26OCT2700-T112999.99', title: 'Bitcoin price on Oct 27, 2026 at 12am EDT?', sub: '$113,000 or above'}));
    assert.doesNotMatch(f.root.innerHTML, /Bitcoin (?:above \S+|\S+ or above) at 5pm ET ·/, 'the midnight contract is not the 5pm market');
    assert.match(f.root.innerHTML, /Bitcoin \$113,000 or above at midnight ET\u00a0· <span data-close="[^"]+" data-form="status" data-skew="\d+">Open on Kalshi<\/span><\/p>/, 'named by its own close');
    const next = f.root.querySelector('.mk-next');
    assert.match(next.textContent, /Tau researches only the 5pm ET close of this ladder, so your strategies don’t trade this contract\./);
    assert.deepEqual(next.querySelectorAll('a').map((a) => a.getAttribute('href')), ['/research?new=1&amp;market=btc_daily']);
    assert.equal(next.querySelector('a.primary'), null, 'no research button that reads as researching this contract');
  });

  // Walked 2026-10-30: a page headed "$113,000 or above" said "Bitcoin above $112,999.99 at 5pm ET" on the line under it,
  // two prices for one line. A KXBTCD -T contract is Yes above its strike (btc_spot.contract_strike), so a strike a cent
  // under a whole dollar reads as Kalshi names it; any other strike, and a KXBTC end (no side in its ticker), keeps its figure.
  test(`${name}: the line under a Bitcoin page's heading names its strike as the heading does, "$113,000 or above"`, async () => {
    const deck = (f) => f.root.querySelector('.board-title .deck').textContent;
    const f = await open(page({ticker: 'KXBTCD-26OCT2617-T112999.99', sub: '$113,000 or above'}));
    assert.match(deck(f), /^Bitcoin \$113,000 or above at 5pm ET · /);
    assert.doesNotMatch(f.root.innerHTML, /Bitcoin above \$112,999\.99/);
    // Display only: the page still reads the contract from the server by its own ticker, which the line never shows.
    assert.doesNotMatch(deck(f), /KXBTCD/);
    assert.ok(f.requests.some(({path}) => path === '/api/explore/market?ticker=KXBTCD-26OCT2617-T112999.99'), f.requests.map(({path}) => path).join(', '));
    // Another hour of the ladder reads the same way at its own close.
    const noon = await open(page({ticker: 'KXBTCD-26OCT2612-T68499.99', title: 'Bitcoin price at 12pm EDT?', sub: '$68,500 or above'}));
    assert.match(deck(noon), /^Bitcoin \$68,500 or above at noon ET · /);
    // A strike that isn't a cent under a whole dollar keeps its exact figure.
    const exact = await open(page({ticker: 'KXBTCD-26OCT2617-T114000', sub: '$114,000.01 or above'}));
    assert.match(deck(exact), /^Bitcoin above \$114,000 at 5pm ET · /);
    const cents = await open(page({ticker: 'KXBTCD-26OCT2617-T113499.5', sub: ''}));
    assert.match(deck(cents), /^Bitcoin above \$113,499\.5 at 5pm ET · /);
    // A KXBTC range end's ticker doesn't say which way it points: its figure stays as the ticker gives it.
    const end = await open(page({ticker: 'KXBTC-26OCT2617-T114999.99', series: 'KXBTC', title: 'Bitcoin price range at 5pm EDT?', sub: '$115,000 or above'}));
    assert.match(deck(end), /^Bitcoin range end at \$114,999\.99, 5pm ET · /);
  });

  test(`${name}: on a phone the price chart is drawn near the width it shows at, so its labels stay legible`, async () => {
    const wide = await open(page());
    assert.match(wide.root.querySelector('.pchart').getAttribute('viewBox'), /^0 0 760 /);
    const f = await open(page(), true);
    assert.match(f.root.querySelector('.pchart').getAttribute('viewBox'), /^0 0 340 220$/);
  });

  test(`${name}: the market page's raw candles come 25 to a page, so its actions stay within reach`, async () => {
    const f = await open(page());
    const raw = f.root.querySelector('#rawsect');
    assert.equal(raw.querySelectorAll('tbody tr').length, 25);
    // Walked 2026-10-28: the chart said "Kalshi per-minute candles", a trader's word; it says how often it has a price.
    for (const [period_min, words] of [[1, 'A price each minute'], [60, 'A price each hour'], [1440, 'A price each day']]) {
      const g = await open(page({period_min}));
      const head = g.root.querySelectorAll('.sect-head').find((h) => /Price history/.test(h.textContent));
      assert.match(head.textContent, new RegExp(`Yes price\\s?· ${words}, from Kalshi`));
      assert.doesNotMatch(g.root.querySelector('#main').textContent, /candle/i);
    }
    const empty = await open(page({points: []}));
    assert.match(empty.root.querySelector('#rawsect').textContent, /Kalshi has no price history for this market yet\./);
    assert.match(raw.textContent, /Page 1 of 6 · 130 points/);
  });

  // Walk 2026-10-30, a settled Bitcoin contract with one price left in its window: "1 per-minute points" and "1 points".
  test(`${name}: a market page with one price says "1 point", not "1 points"`, async () => {
    const f = await open(page({points: [{t: 1793012400, yes: .97, vol: 3}]}));
    const head = f.root.querySelectorAll('.sect-head').find((h) => /Raw data/.test(h.textContent));
    assert.match(head.textContent, /1 per-minute point\u00a0· newest first/);
    assert.match(f.root.querySelector('#rawsect').textContent, /Page 1 of 1\u00a0· 1 point$/);
    assert.doesNotMatch(f.root.querySelector('#main').textContent, /\b1 (?:per-minute )?points\b/);
    const two = await open(page({points: [{t: 1793012400, yes: .5, vol: 1}, {t: 1793012460, yes: .5, vol: 1}]}));
    assert.match(two.root.querySelector('#rawsect').textContent, /Page 1 of 1\u00a0· 2 points$/);
  });

  // A Bitcoin contract's page: where stored spot is against the strike (/api/explore/spot), in its own section.
  const SPOT = {ticker: 'KXBTCD-26OCT2617-T112999.99', spot: {price: 113420, at: '2026-10-26T11:00:00Z', age_s: 4, stale: false},
    strike: {kind: 'above', value: 112999.99, lo: null, hi: null, inclusive: false, from: 'ticker'},
    vs: {side: 'above', diff: 420.01, pct: 0.372, yes: true}, close_time: '2026-10-26T21:00:00Z', secs_left: 4320, as_of: '2026-10-26T11:00:04Z'};
  const openSpot = async (spotReply, over = {}) => {
    const asked = [];
    const f = frontend({fetchImpl: (path) => {
      asked.push(path);
      if (path.startsWith('/api/explore/market?')) return response(page({ticker: SPOT.ticker, ...over}));
      if (path.startsWith('/api/explore/spot?')) return spotReply(path);
      return response({});
    }});
    f.S.me.markets = MARKETS;
    f.location.pathname = '/explore'; f.location.search = '?m=' + encodeURIComponent(over.ticker || SPOT.ticker);
    await f.viewExplore(); await settle();
    return {f, asked, body: () => f.root.querySelector('#mk-spot-body')};
  };

  test(`${name}: a Bitcoin contract's page says where Bitcoin is against the strike, how fresh that is, and the time left`, async () => {
    const {asked, body} = await openSpot(() => response(SPOT));
    assert.equal(body().closest('section').querySelector('h2').textContent, 'Bitcoin vs the strike');
    assert.deepEqual(asked.filter((p) => p.startsWith('/api/explore/spot?')), ['/api/explore/spot?ticker=KXBTCD-26OCT2617-T112999.99']);
    const html = body().innerHTML;
    assert.match(html, /Bitcoin now<\/dt><dd><span class="fig ">\$113,420\.00<\/span><\/dd><dd class="sub-fig">Coinbase · 4s ago</);
    assert.match(html, />Strike<\/dt>.*>\$112,999\.99<.*Yes if Bitcoin settles above\u00a0it/);
    assert.match(html, />Spot vs strike<\/dt><dd><span class="fig ">\+\$420\.01<\/span><\/dd><dd class="sub-fig">0\.37% above the strike · on the Yes side</);
    assert.match(html, />Time left<\/dt>.*>1 hr 12 min<.*closes /);
    assert.doesNotMatch(html, /fig-behind|KXBTCD ·|BTC-USD/);
    // A 15-minute window's start price pays Yes at or above it (greater_or_equal), and the page says so.
    const {body: m15} = await openSpot(() => response({...SPOT, strike: {...SPOT.strike, value: 113384.12, inclusive: true, from: 'record'}}),
      {ticker: 'KXBTC15M-26OCT262345-45', series: 'KXBTC15M'});
    assert.match(m15().innerHTML, />Target price<\/dt><dd><span class="fig ">\$113,384\.12<\/span><\/dd><dd class="sub-fig">Yes if Bitcoin settles at or above\u00a0it</);
  });

  // Walked 2026-10-30: a page headed "$113,000 or above" (Kalshi's name for the contract) said "Strike $112,999.99 \u00b7 Yes
  // if Bitcoin settles above it" under it. Both are right, but one line read as two prices. The strike and the distance
  // read in the heading's terms, and spot on either side of the line still lands on the side that pays.
  test(`${name}: a page headed "$113,000 or above" gives its strike as $113,000, and measures spot from it`, async () => {
    const HEAD = {sub: '$113,000 or above'};
    const at = (price, vs) => openSpot(() => response({...SPOT, spot: {...SPOT.spot, price}, vs}), HEAD);
    let {f, body} = await at(113420, SPOT.vs);
    assert.match(f.root.querySelector('h1').textContent, /\$113,000 or above/);
    let html = body().innerHTML;
    assert.match(html, />Strike<\/dt><dd><span class="fig ">\$113,000<\/span><\/dd><dd class="sub-fig">Yes at \$113,000 or\u00a0above</);
    assert.match(html, />Spot vs strike<\/dt><dd><span class="fig ">\+\$420\.00<\/span><\/dd><dd class="sub-fig">0\.37% above the strike\u00a0\u00b7 on the Yes side</);
    assert.doesNotMatch(html, /112,999\.99|420\.01/);
    f.clearTimers();
    // Spot at $113,000.00 is a cent above the stored strike: at the heading's line, on the Yes side.
    ({f, body} = await at(113000, {side: 'above', diff: 0.01, pct: 0, yes: true}));
    assert.match(body().innerHTML, />Spot vs strike<\/dt><dd><span class="fig ">At the strike<\/span><\/dd><dd class="sub-fig">on the Yes side</);
    f.clearTimers();
    // Spot at $112,999.99 is on the stored strike, which doesn't pay: a cent under the heading's line, on the No side.
    ({f, body} = await at(112999.99, {side: 'at', diff: 0, pct: 0, yes: false}));
    assert.match(body().innerHTML, />Spot vs strike<\/dt><dd><span class="fig ">\u2212\$0\.01<\/span><\/dd><dd class="sub-fig">under 0\.01% below the strike\u00a0\u00b7 on the No side</);
    f.clearTimers();
    // A heading with cents keeps them ("$114,000.01 or above" over a $114,000 strike).
    ({f, body} = await openSpot(() => response({...SPOT, strike: {...SPOT.strike, value: 114000}, vs: {side: 'below', diff: -580, pct: -0.509, yes: false}}),
      {sub: '$114,000.01 or above'}));
    html = body().innerHTML;
    assert.match(html, />Strike<\/dt><dd><span class="fig ">\$114,000\.01<\/span><\/dd><dd class="sub-fig">Yes at \$114,000\.01 or\u00a0above</);
    assert.match(html, />Spot vs strike<\/dt><dd><span class="fig ">\u2212\$580\.01<\/span><\/dd><dd class="sub-fig">0\.51% below the strike\u00a0\u00b7 on the No side</);
    f.clearTimers();
    // A heading whose figure isn't this strike's (the stored $112,999.99 under "$113,500 or above") keeps the stored strike.
    ({f, body} = await openSpot(() => response(SPOT)));
    assert.match(body().innerHTML, />Strike<\/dt>.*>\$112,999\.99<.*Yes if Bitcoin settles above\u00a0it/);
    f.clearTimers();
  });

  // Walk 2026-10-30: a 15-minute window's page went on measuring spot against its target after the close ("+$71.87 ·
  // 0.06% above the target price · on the Yes side" a minute later), read as its result. Past the close the figure says
  // Bitcoin's price since doesn't change it, on the poll after the close as on a page opened after it.
  test(`${name}: past its close a Bitcoin contract's page stops measuring spot against the strike`, async () => {
    const CLOSED = />Spot vs strike<\/dt><dd><span class="fig ">—<\/span><\/dd><dd class="sub-fig">Closed: Bitcoin’s price since the close doesn’t change the result</;
    const {f, body} = await openSpot(() => response({...SPOT, secs_left: 0}));
    const html = body().innerHTML;
    assert.match(html, CLOSED);
    assert.doesNotMatch(html, /on the (Yes|No) side|\+\$420|above the strike/);
    assert.match(html, />Bitcoin now<\/dt><dd><span class="fig ">\$113,420\.00</, 'the price now still shows');
    assert.match(html, />Time left<\/dt>.*>Closed</);
    f.clearTimers();
    // Open across the close: the poll after it drops the side.
    let reads = 0;
    const g = await openSpot(() => response({...SPOT, secs_left: ++reads === 1 ? 40 : 0}));
    assert.match(g.body().innerHTML, /on the Yes side/);
    for (const run of [...g.f.intervals.values()]) await run(); await settle();
    assert.ok(reads >= 2, 'the spot poll read again');
    assert.match(g.body().innerHTML, CLOSED);
    g.f.clearTimers();
    // A 15-minute window's line read from its title, and a bucket, say theirs.
    const m15 = await openSpot(() => response({...SPOT, strike: null, vs: null, secs_left: 0}),
      {ticker: 'KXBTC15M-26OCT262345-45', series: 'KXBTC15M', title: 'BTC price up in next 15 mins?', sub: 'Target Price: $113,512.08'});
    assert.match(m15.body().innerHTML, />Spot vs target price<\/dt><dd><span class="fig ">—</);
    assert.doesNotMatch(m15.body().innerHTML, /below the target price|on the No side/);
    m15.f.clearTimers();
    const b = await openSpot(() => response({...SPOT, strike: {kind: 'range', value: 113250, lo: 113000, hi: 113499.99, inclusive: true, from: 'record'},
      vs: {side: 'inside', diff: 0, pct: 0, yes: true, to_lo: 420, to_hi: 79.99}, secs_left: 0}), {ticker: 'KXBTC-26OCT2617-B113250', series: 'KXBTC'});
    assert.match(b.body().innerHTML, />Spot vs bucket<\/dt><dd><span class="fig ">—</);
    assert.doesNotMatch(b.body().innerHTML, /Inside|on the Yes side/);
    b.f.clearTimers();
  });

  // A 15-minute window's page said "This window's start price isn't stored yet" under a heading reading "Target Price:
  // $113,512.08" (Kalshi's subtitle): with no stored strike the page takes it from the contract's own name and says so.
  test(`${name}: a 15-minute window with no stored strike reads its target price from the contract's title, and says so`, async () => {
    const M15 = {ticker: 'KXBTC15M-26OCT262345-45', series: 'KXBTC15M', title: 'BTC price up in next 15 mins?', sub: 'Target Price: $113,512.08'};
    const none = {...SPOT, ticker: M15.ticker, strike: null, vs: null};
    let {f, body} = await openSpot(() => response(none), M15);
    assert.match(f.root.querySelector('h1').textContent, /Target Price: \$113,512\.08/);
    let html = body().innerHTML;
    // The section, the figure and the distance all name it as the title does: "Bitcoin vs the strike" over a "Strike"
    // beside "Spot vs target price" named one line twice.
    assert.equal(body().closest('section').querySelector('h2').textContent, 'Bitcoin vs the target price');
    assert.match(html, />Target price<\/dt><dd><span class="fig ">\$113,512\.08<\/span><\/dd><dd class="sub-fig">Read from the contract’s title</);
    // Spot is measured against it as the server measures a strike line: by how much, never which side pays. It is
    // named as the title names it (and as Explore's list does), "target price", not "strike".
    assert.match(html, />Spot vs target price<\/dt><dd><span class="fig ">−\$92\.08<\/span><\/dd><dd class="sub-fig">0\.08% below the target price</);
    assert.doesNotMatch(html, /isn’t stored yet|on the (Yes|No) side|Spot vs strike|the strike|>Strike</);
    // Spot exactly on it says so in the same words.
    ({body} = await openSpot(() => response({...none, spot: {...SPOT.spot, price: 113512.08}}), M15));
    html = body().innerHTML;
    assert.match(html, />Spot vs target price<\/dt><dd><span class="fig ">At the target price</);
    // A stored start price still wins over the title, with the server's distance; on a 15-minute window it is still
    // its target price, as Kalshi names it.
    ({body} = await openSpot(() => response({...SPOT, ticker: M15.ticker, strike: {...SPOT.strike, value: 113384.12, inclusive: true, from: 'record'}}), M15));
    html = body().innerHTML;
    assert.match(html, />Target price<\/dt><dd><span class="fig ">\$113,384\.12<\/span><\/dd><dd class="sub-fig">Yes if Bitcoin settles at or above\u00a0it</);
    assert.match(html, />Spot vs target price<\/dt><dd><span class="fig ">\+\$420\.01<\/span><\/dd><dd class="sub-fig">0\.37% above the target price\u00a0· on the Yes side</);
    assert.doesNotMatch(html, /contract’s title|>Strike<|the strike/);
    // A stored strike on any other market keeps "strike" (the first case above).
    // Neither stored nor in the title: the honest line stays.
    ({body} = await openSpot(() => response(none), {...M15, sub: ''}));
    html = body().innerHTML;
    assert.match(html, />Target price<\/dt><dd><span class="fig ">—<\/span><\/dd><dd class="sub-fig">This window’s start price isn’t stored yet</);
    assert.equal(body().closest('section').querySelector('h2').textContent, 'Bitcoin vs the target price');
    assert.doesNotMatch(html, /Spot vs|>Strike</);
  });

  test(`${name}: a stored spot over two minutes old stays up and says plainly how old the feed is`, async () => {
    const {body} = await openSpot(() => response({...SPOT, spot: {...SPOT.spot, age_s: 420, stale: true}, vs: {side: 'below', diff: -499.99, pct: -0.442, yes: false}}));
    const html = body().innerHTML;
    assert.match(html, /class="m fig-behind"><dt class="lab">Bitcoin now<\/dt><dd><span class="fig ">\$113,420\.00<\/span><\/dd><dd class="sub-fig">Spot feed is 7 min old</);
    // The distance was measured from that old price, and its label says so too.
    assert.match(html, />Spot vs strike, 7 min ago<\/dt><dd><span class="fig ">−\$499\.99<\/span><\/dd><dd class="sub-fig">0\.44% below the strike · on the No side</);
  });

  test(`${name}: with no stored spot the section says so and still gives the strike and the time left`, async () => {
    const {body} = await openSpot(() => response({...SPOT, spot: null, vs: null}));
    const html = body().innerHTML;
    assert.match(html, />Bitcoin now<\/dt><dd><span class="fig ">—<\/span><\/dd><dd class="sub-fig">No stored price in the last day</);
    assert.match(html, />\$112,999\.99</); assert.match(html, />1 hr 12 min</);
    assert.doesNotMatch(html, /Spot vs/);
  });

  test(`${name}: a range bucket says whether spot is inside it, and how far outside it when not`, async () => {
    const bucket = {kind: 'range', value: 113249.99, lo: 113000, hi: 113499.99, inclusive: true, from: 'record'};
    let {body} = await openSpot(() => response({...SPOT, ticker: 'KXBTC-26OCT2617-B113250', strike: bucket, vs: {side: 'inside', diff: 0, pct: 0, yes: true, to_lo: 420, to_hi: 79.99}}),
      {ticker: 'KXBTC-26OCT2617-B113250', series: 'KXBTC'});
    let html = body().innerHTML;
    assert.match(html, />Bucket<\/dt><dd><span class="fig ">\$113,000\.00 to \$113,499\.99<\/span>/);  // to the cent, as Kalshi's own bounds
    assert.match(html, />Spot vs bucket<\/dt><dd><span class="fig ">Inside<\/span><\/dd><dd class="sub-fig">\$420\.00 above its floor · \$79\.99 below its top · on the Yes side</);
    ({body} = await openSpot(() => response({...SPOT, strike: bucket, vs: {side: 'above', diff: 100.02, pct: 0.088, yes: false}}), {ticker: 'KXBTC-26OCT2617-B113250', series: 'KXBTC'}));
    html = body().innerHTML;
    assert.match(html, />\+\$100\.02<\/span><\/dd><dd class="sub-fig">0\.09% above its top · on the No side</);
    // From the ticker alone only the bucket's centre is known, and the page says so.
    ({body} = await openSpot(() => response({...SPOT, strike: {...bucket, lo: null, hi: null, value: 113250, from: 'ticker'}, vs: {side: 'below', diff: -250, pct: -0.221, yes: null}}),
      {ticker: 'KXBTC-26OCT2617-B113250', series: 'KXBTC'}));
    html = body().innerHTML;
    assert.match(html, />Bucket centre<\/dt>.*its edges aren’t stored/);
    assert.match(html, />Spot vs centre<\/dt><dd><span class="fig ">−\$250\.00<\/span><\/dd><dd class="sub-fig">0\.22% below its centre</);
    assert.doesNotMatch(html, /on the (Yes|No) side/);
  });

  // Walk 2026-10-31: a double tap on the spot's Try again asked twice, and the section drawn again dropped focus to the
  // page's body. One read a press; focus goes into what came in, or to the new Try again.
  test(`${name}: the spot's Try again asks once a press and puts focus into what came in`, async () => {
    let calls = 0, release = null;
    const {f, body} = await openSpot(() => (++calls === 1 ? response({error: 'Bitcoin’s latest price didn’t load. Try again in a moment.'}, 503)
      : new Promise((ok) => { release = () => ok(response(SPOT)); })));
    const again = body().querySelector('[data-spot-retry]');
    f.document.activeElement = again;
    again.onclick(); again.onclick(); await settle();
    assert.equal(calls, 2, 'the second tap while the read is out asks nothing');
    assert.equal(again.disabled, true);
    release(); await settle();
    assert.match(body().innerHTML, /\+\$420\.01/);
    assert.ok(body().focusOptions && body().focusOptions.preventScroll === true, 'focus goes into the section');
    f.clearTimers && f.clearTimers();
  });

  // Walk 2026-10-31: the market's own Try again draws the whole page again, and focus fell to the page's body.
  test(`${name}: a market read's Try again puts focus on the market's heading, or on the new Try again when it fails again`, async () => {
    let calls = 0;
    const f = frontend({fetchImpl: (path) => (path.startsWith('/api/explore/market?')
      ? (++calls < 3 ? response({error: 'Kalshi didn’t send this market just now. Try again in a minute.'}, 502) : response(page()))
      : response({}))});
    f.location.pathname = '/explore'; f.location.search = '?m=KXFEDDECISION-26DEC-H0';
    await f.viewExplore(); await settle();
    let again = f.root.querySelector('#mk-retry');
    f.document.activeElement = again;
    await again.onclick(); await settle();
    const still = f.root.querySelector('#mk-retry');
    assert.ok(still && still !== again, 'failed again: a new Try again');
    assert.ok(still.focusOptions && still.focusOptions.preventScroll === true, 'focus on the new Try again');
    f.document.activeElement = still;
    await still.onclick(); await settle();
    assert.equal(f.root.querySelector('#mk-retry'), null);
    const head = f.root.querySelector('main h1');
    assert.ok(head.focusOptions && head.focusOptions.preventScroll === true, 'the market back: its heading takes focus');
    f.clearTimers && f.clearTimers();
  });

  test(`${name}: the rest of a Bitcoin market's page draws while its spot read is still out`, async () => {
    const {f, body} = await openSpot(() => new Promise(() => {}));
    assert.match(f.root.innerHTML, /How it settles/); assert.ok(f.root.querySelector('#rawsect'));
    assert.match(body().innerHTML, /Reading Bitcoin’s latest stored price…/);
  });

  test(`${name}: a failed spot read says so with Try again, and the retry fills the section`, async () => {
    let calls = 0;
    const {body} = await openSpot(() => (++calls === 1 ? response({error: 'Bitcoin’s latest price didn’t load. Try again in a moment.'}, 503) : response(SPOT)));
    assert.match(body().innerHTML, /Bitcoin’s latest price didn’t load\. Try again in a moment\./);
    await body().querySelector('[data-spot-retry]').onclick(); await settle();
    assert.match(body().innerHTML, /\+\$420\.01/);
    // Walk 2026-10-28: Tau's generic words (a 500) or no reply said only "Something went wrong on our side." in the
    // section. It names what didn't load and that the rest of the page is there.
    for (const [answer, why] of [[() => response({error: 'Something went wrong on our side. It’s been logged.'}, 500), 'Something went wrong on our side. It’s been logged.'],
      [() => ({ok: false, status: 500, json: async () => { throw new SyntaxError('Unexpected token <'); }}), 'Tau is having trouble right now. Try again in a moment.']]) {
      const g = await openSpot(answer);
      assert.equal(g.body().querySelector('p.hint').textContent.trim(), `Bitcoin’s latest stored price didn’t load. ${why} Everything else on this page did. Try again`);
      assert.match(g.f.root.innerHTML, /How it settles/);
      g.f.clearTimers && g.f.clearTimers();
    }
  });

  // The figures carry the age Tau read them at ("Coinbase · 4s ago"), which stood still while the 15s poll
  // failed (a train, a lift): once it has failed for about two polls, a line says how old they really are.
  test(`${name}: spot figures a failing poll left up say how old they are, and the next good read clears it`, async () => {
    let fail = false;
    const {f, body} = await openSpot(() => (fail ? response({error: 'Something went wrong on our side.'}, 500) : response(SPOT)));
    const note = () => f.root.querySelector('#mk-spot-stale').textContent;
    const tick = async () => { for (const run of [...f.intervals.values()]) await run(); await settle(); };
    assert.equal(note(), '');
    fail = true;
    f.shiftClock(31000); await tick();
    assert.match(note(), /^Last updated 3\ds ago, retrying$/);
    assert.match(body().innerHTML, /Coinbase\u00a0· 4s ago/, 'the last figures stay up');
    fail = false;
    f.shiftClock(31000); await tick(); await tick();
    assert.equal(note(), '');
    f.clearTimers();
  });

  test(`${name}: a market that isn't a Bitcoin contract, or a settled one, has no spot section and asks for none`, async () => {
    const {f, asked} = await openSpot(() => response(SPOT), {ticker: 'KXETHD-26OCT2617-T4000', series: 'KXETHD'});
    assert.equal(f.root.querySelector('#mk-spot'), null);
    assert.deepEqual(asked.filter((p) => p.startsWith('/api/explore/spot?')), []);
    // A settled one's read started with the page's (it isn't known to be settled until then); it is never drawn.
    const {f: g} = await openSpot(() => response(SPOT), {result: 'yes', status: 'finalized'});
    assert.equal(g.root.querySelector('#mk-spot'), null);
  });

  // With Kalshi unreachable the page draws the Explore snapshot: its close (from the ticker) is a time, and the raw
  // data section said "Waiting on Kalshi for the candles." under a chart that already said they didn't load.
  test(`${name}: a market drawn from the snapshot says when it closes and that its candles didn't come, not that it waits`, async () => {
    // A close five hours off: one already past reads "Closed" (the next case).
    const closeAt = new Date(Date.now() + 5 * 3600e3);
    const f = await open(page({points: [], period_min: null, history_unavailable: true, snapshot: true, rules: undefined, close_time: closeAt.toISOString()}));
    assert.match(f.root.innerHTML, /Price history didn’t load/);
    const raw = f.root.querySelector('#rawsect').innerHTML;
    assert.match(raw, /None to show: Kalshi didn’t send this market’s price history just now\. Try again under Price history\./);
    assert.doesNotMatch(raw, /Waiting/);
    const closes = /<dt class="lab">(?:<span[^>]*>)?Closes(?:<\/span>)?<\/dt><dd><span class="fig[^"]*">(.*?)<\/span>/.exec(f.root.innerHTML);
    const hhmm = String(closeAt.getHours()).padStart(2, '0') + ':' + String(closeAt.getMinutes()).padStart(2, '0');
    assert.ok(closes && closes[1].includes(hhmm) && !/—/.test(closes[1]), closes && closes[1]);
  });

  // Walked 2026-10-28 with a 15-minute window three minutes from its close: the page's Closes figure gave only the time,
  // the line above it said "Open for trading" and the figure still read "Closes 01:39 CDT" after 01:39 had passed.
  test(`${name}: a contract near its close counts down on its page without a reload, and says closed once past`, async () => {
    const now = new Date();
    const f = await open(page({ticker: 'KXBTCD-26OCT2803-T112999.99', as_of: now.toISOString(), close_time: new Date(now.getTime() + 190e3).toISOString()}));
    const closes = () => f.root.querySelectorAll('.figures .m').find((m) => /^Clos/.test(m.querySelector('dt').textContent));
    assert.equal(closes().querySelector('dt').textContent, 'Closes');
    assert.equal(closes().querySelector('dt [data-close]').getAttribute('data-form'), 'lab', 'the label is on the clock too');
    assert.equal(closes().querySelector('.sub-fig [data-close]').textContent, 'in 3\u00a0min', 'the number keeps its unit');
    const tick = async () => { for (const run of [...f.intervals.values()]) await run(); await settle(); };
    f.shiftClock(65000); await tick();
    assert.equal(closes().querySelector('.sub-fig [data-close]').textContent, 'in 2\u00a0min');
    f.shiftClock(130000); await tick();
    assert.equal(closes().querySelector('.sub-fig [data-close]').textContent, 'Closed, result pending');
    // Walked 2026-10-30: the figure's own label still said "Closes 04:35 EDT" over that line. It turns with it, to
    // "Closed 04:35 EDT", as a page opened after the close reads; the time itself stays.
    assert.equal(closes().querySelector('dt [data-close]').textContent, 'Closed');
    assert.match(closes().querySelector('dd .fig').textContent, /^(?:[A-Z][a-z]{2} \d{1,2}, )?\d\d:\d\d/);  // a close past midnight carries its date
    // A market read after its close (Kalshi's "closed", the result not in) is headed "Closed" from the start.
    const g = await open(page({status: 'closed', close_time: new Date(now.getTime() - 60e3).toISOString()}));
    assert.ok(g.root.querySelectorAll('.figures dt').some((dt) => dt.textContent === 'Closed'));
    assert.ok(!g.root.querySelectorAll('.figures dt').some((dt) => dt.textContent === 'Closes'));
    f.clearTimers && f.clearTimers(); g.clearTimers && g.clearTimers();
  });

  // After that, the line under the page's name still said "Open for trading" until a reload, while the Closes and Time
  // left figures under it had already turned to "Closed". It follows the same clock; Kalshi's own closed and settled
  // statuses read as Kalshi sent them. Closes sit half a second off a whole second from the read, and each check is
  // tens of seconds from the close, so a slow runner's milliseconds between the read and the draw never decide it.
  test(`${name}: an open market's status line says closed once its close passes, without a reload`, async () => {
    const now = new Date();
    const f = await open(page({ticker: 'KXBTCD-26OCT2803-T112999.99', as_of: now.toISOString(), close_time: new Date(now.getTime() + 150.5e3).toISOString()}));
    const status = () => f.root.querySelector('.board-title .deck [data-close]');
    const deck = () => f.root.querySelector('.board-title .deck').textContent;
    const closes = () => f.root.querySelectorAll('.figures .m').find((m) => /^Clos/.test(m.querySelector('dt').textContent));
    assert.equal(status().textContent, 'Open on Kalshi');
    assert.match(deck(), / · Open on Kalshi$/);
    const tick = async () => { for (const run of [...f.intervals.values()]) await run(); await settle(); };
    f.shiftClock(60000); await tick();
    assert.equal(status().textContent, 'Open on Kalshi', 'a minute and a half still to go');
    f.shiftClock(120000); await tick();
    assert.equal(status().textContent, 'Closed, result pending');
    assert.equal(closes().querySelector('.sub-fig [data-close]').textContent, 'Closed, result pending', 'the line and the Closes figure agree');
    f.clearTimers && f.clearTimers();
    // A market Kalshi still calls active, read after its close, says closed from the start.
    const late = await open(page({as_of: now.toISOString(), close_time: new Date(now.getTime() - 90.5e3).toISOString()}));
    assert.equal(late.root.querySelector('.board-title .deck [data-close]').textContent, 'Closed, result pending');
    assert.doesNotMatch(late.root.querySelector('.board-title .deck').textContent, /Open on Kalshi/);
    assert.match(late.root.querySelector('.board-title .deck').textContent, / · Closed, result pending$/);
    late.clearTimers && late.clearTimers();
    // Kalshi's other statuses are its own word, on no clock: they read the same before and after the close.
    for (const [over, words] of [[{status: 'closed'}, 'Closed, result pending'], [{status: 'determined'}, 'Result in, paying out'],
      [{status: 'finalized', result: 'yes', points: []}, 'Settled'], [{status: 'settled', result: 'no', points: []}, 'Settled'], [{status: 'paused'}, 'Trading paused']]) {
      const g = await open(page({...over, as_of: now.toISOString(), close_time: new Date(now.getTime() + 150.5e3).toISOString()}));
      const line = () => g.root.querySelector('.board-title .deck').textContent;
      assert.equal(g.root.querySelector('.board-title .deck [data-close]'), null, over.status);
      assert.ok(line().endsWith(' · ' + words), `${over.status}: ${line()}`);
      g.shiftClock(180000); for (const run of [...g.intervals.values()]) await run(); await settle();
      assert.ok(line().endsWith(' · ' + words), `${over.status} after the close: ${line()}`);
      assert.doesNotMatch(line(), /Open on Kalshi/);
      g.clearTimers && g.clearTimers();
    }
  });

  test(`${name}: a settled market's page says it closed and how it settled, not a result still expected`, async () => {
    const f = await open(page({status: 'finalized', result: 'yes', settles_at: '2026-10-26T21:05:00Z', points: []}));
    const dts = f.root.querySelectorAll('.figures dt').map((dt) => dt.textContent);
    assert.ok(dts.includes('Result') && dts.includes('Closed') && !dts.includes('Closes'), dts.join());
    const head = f.root.querySelectorAll('.sect-head').find((h) => /How it settles/.test(h.textContent));
    assert.equal(head.querySelector('p').textContent, 'Settled\u00a0· Yes');
    assert.doesNotMatch(f.root.innerHTML, /Result expected/);
  });

  // Walked 2026-10-30: the reader's own position in a 15-minute contract past its close, not settled yet, read "Open,
  // settles 04:15 UTC" in its Status cell, a time already gone, under a status line saying "Closed, result pending".
  // It says the same as the line once the close passes, on the same clock, without a reload; before the close and for
  // a settled position it reads as before. Display only: the row is still open, with its cost and its book's sums.
  test(`${name}: the reader's open position past its contract's close says "Closed, result pending", flipping at the close`, async () => {
    const now = Date.now(), soon = new Date(now + 150.5e3).toISOString(), gone = new Date(now - 90.5e3).toISOString();
    const ticker = 'KXFEDDECISION-26DEC-H0';
    const held = (over) => ({id: 1, title: 'Drift', strategy_id: 1, ticker, side: 'yes', qty: 3, entry_price: .22, cost: .68, unrealized: null,
      mode: 'paper', status: 'open', market_close_time: soon, ...over});
    const done = held({id: 2, status: 'closed', close_reason: 'settled', exit_price: 1, pnl: .76, closed_at: gone, market_close_time: gone});
    let reads = 0;
    const body = page({ticker, series: 'KXFEDDECISION', title: 'Fed decision in Dec 2026?', sub: 'Hike 0bps', as_of: new Date(now).toISOString(),
      close_time: soon, mine: {open: [held()], closed: [done]}});
    const f = frontend({fetchImpl: (path) => (path.startsWith('/api/explore/market?') ? (reads++, response(body)) : response({}))});
    f.S.me.markets = MARKETS; f.location.pathname = '/explore'; f.location.search = '?m=' + ticker;
    await f.viewExplore(); await settle();
    // A cell's own text, or its clock span's (the harness rewrites only the span the clock writes to).
    const status = () => f.root.querySelectorAll('td').filter((td) => td.getAttribute('data-lab') === 'Status').map((td) => (td.querySelector('[data-close]') || td).textContent);
    const [openWas, doneWas] = status();
    assert.match(openWas, /^Open, settles (?:[A-Z][a-z]{2} \d{1,2}, |today, |tomorrow, )?\d\d:\d\d \S+$/, 'before the close: as before');
    if (new Date(soon).toDateString() === new Date(Date.now()).toDateString()) assert.match(openWas, /^Open, settles today, /, 'later today: says today');
    assert.match(doneWas, /^Closed \(settled\) @ /);
    const sums = f.root.querySelector('.mk-book .hint').textContent;
    assert.match(sums, /^1 open at cost \+ fees \$0\.68/);
    const before = reads;
    f.shiftClock(180e3); for (const run of [...f.intervals.values()]) await run(); await settle();
    assert.equal(reads, before, 'no reload');
    assert.deepEqual(status(), ['Closed, result pending', doneWas], 'the open row follows the clock; the settled row is unchanged');
    assert.equal(f.root.querySelector('.mk-book .hint').textContent, sums, 'still one open position, at the same cost');
    f.clearTimers && f.clearTimers();
    // Read after its close (Kalshi still settling it): it says so from the start.
    const late = await open(page({ticker, series: 'KXFEDDECISION', status: 'closed', close_time: gone, mine: {open: [held({market_close_time: gone})], closed: []}}));
    const cell = late.root.querySelectorAll('td').find((td) => td.getAttribute('data-lab') === 'Status');
    assert.equal(cell.textContent, 'Closed, result pending');
    assert.doesNotMatch(late.root.innerHTML, /Open, settles/);
    late.clearTimers && late.clearTimers();
  });

  // Walked 2026-10-28: a far strike nobody had traded (no bid, a 2¢ ask) read "—" over only "as of 01:36 CDT".
  test(`${name}: a contract nobody has traded says so under its price, with the side of the book there is`, async () => {
    const f = await open(page({yes_bid: '0', yes_ask: '0.02', last: '0', volume_24h: '0', open_interest: '0'}));
    const price = f.root.querySelectorAll('.figures .m').find((m) => m.querySelector('dt').textContent === 'Yes price');
    assert.equal(price.querySelector('.fig').textContent, '—');
    assert.match(price.querySelector('.sub-fig').textContent, /^No trades yet\u00a0· no bid\u00a0\/ ask\u00a02¢\u00a0· as\u00a0of\u00a0/);
    const bidOnly = await open(page({yes_bid: '0.03', yes_ask: '0', last: '0'}));
    assert.match(bidOnly.root.innerHTML, /No trades yet\u00a0· bid\u00a03¢\u00a0\/ no ask/);
  });

  // Walked 2026-10-28: a link to a market Kalshi doesn't have read "Kalshi has no market KXNOPE-26OCT28-X." over a
  // Try again that could only fail the same way.
  test(`${name}: a market Kalshi has no record of says so in words, with only the way back to Explore`, async () => {
    let calls = 0;
    const f = frontend({fetchImpl: (path) => (path.startsWith('/api/explore/market?')
      ? (calls++, response({error: 'Kalshi has no market KXNOPE-26OCT28-X.'}, 404)) : response({}))});
    f.location.pathname = '/explore'; f.location.search = '?m=KXNOPE-26OCT28-X';
    await f.viewExplore(); await settle();
    const main = f.root.querySelector('#main');
    assert.match(main.textContent, /Kalshi has no market at this link\. It may have been taken down, or the link is incomplete\./);
    assert.doesNotMatch(main.innerHTML, /KXNOPE/, 'no raw code from the link');
    assert.equal(main.querySelector('#mk-retry'), null, 'no Try again that can only fail again');
    assert.equal(main.querySelector('a.btn').getAttribute('href'), '/explore');
    assert.equal(calls, 1);
  });

  test(`${name}: Research opened from a market page has that market picked, named on the folded options' line`, async () => {
    const f = frontend({fetchImpl: (path) => {
      if (path.startsWith('/api/runs')) return response({runs: [], counts: {}, policy: null, totals: {tried: 0, passed: 0}, v: 'v1'});
      if (path === '/api/models') return response({models: [], default: ''});
      if (path === '/api/research/context') return response({markets: []});
      return response({});
    }});
    f.S.me.markets = MARKETS; f.S.me.user.autopilot = true;
    f.location.pathname = '/research'; f.location.search = '?new=1&market=btc_daily';
    await f.viewResearch(); await settle();
    const radios = f.root.querySelectorAll('input[name=market]');
    assert.equal(radios.find((r) => r.value === 'btc_daily').checked, true);
    assert.equal(radios.find((r) => r.value === 'nba_game').checked, false);
    // Folded, so Start stays near the idea: the market's open group of rows pushed it below a desktop's first screen.
    assert.equal(f.root.querySelector('#ropts').open, false);
    assert.equal(radios.find((r) => r.value === 'btc_daily').closest('details.mkt-group').open, true);
    // A market the picker doesn't list changes nothing.
    const g = frontend({fetchImpl: (path) => (path.startsWith('/api/runs') ? response({runs: [], counts: {}, v: 'v1'}) : response({markets: [], models: []}))});
    g.S.me.markets = MARKETS; g.S.me.user.autopilot = true;
    g.location.pathname = '/research'; g.location.search = '?market=nope';
    await g.viewResearch(); await settle();
    assert.ok(g.root.querySelectorAll('input[name=market]').filter((r) => r.value).every((r) => !r.checked));
  });

  // Walk 2026-10-27, a Bitcoin market page at 390px: Kalshi's rules read "CF Benchmarks' Bitcoin" with a straight
  // apostrophe and broke "before 5" from "PM EDT"; "bid 58¢" ended a line and "/ ask 61¢" began the next; "Closes Oct
  // 28, 02:45" left "UTC" alone; "Yes if Bitcoin settles above" left "it" alone. A zone with no short name reads "GMT+9".
  test(`${name}: a Bitcoin market page keeps its times, quote and Kalshi's rules on readable lines`, async () => {
    const rules = 'If the simple average of the sixty seconds of CF Benchmarks\' Bitcoin Real-Time Index (BRTI) before 5 PM EDT is above 112999.99 at 5 PM EDT on Oct 27, 2026, then the market resolves to Yes.';
    const f = await open(page({rules, rules_more: 'Kalshi\'s rules don\'t change after a market opens.'}));
    const [main, more] = f.root.querySelectorAll('p.mk-rules').map((p) => p.textContent);
    assert.equal(main, 'If the simple average of the sixty seconds of CF Benchmarks’ Bitcoin Real-Time Index (BRTI) before 5 PM EDT is above 112999.99 at 5 PM EDT on Oct 27, 2026, then the market resolves to Yes.');
    assert.equal(more, 'Kalshi’s rules don’t change after a market opens.');
    assert.doesNotMatch(f.root.innerHTML, /[A-Za-z]'/, 'no straight apostrophe after a letter anywhere on the page');
    const html = f.root.innerHTML;
    assert.match(html, /bid 55¢ \/ ask 57¢/);
    assert.match(html, /as of <time datetime="[^"]+" data-day="kz">[^<·]* (?:[A-Z]{2,5}|GMT[+-]\d{1,2}(?::\d\d)?)<\/time><\/dd>/, 'the read time keeps its zone');
    assert.match(html, /Closes(?:<\/span>)?<\/dt><dd><span class="fig "><time datetime="[^"]+" data-day="kz">[^<]*\d (?:[A-Z]{2,5}|GMT[+-]\d{1,2}(?::\d\d)?)<\/time><\/span>/, 'the close keeps its zone');
  });

  // Explore walk 2026-10-31 (both themes, 1280 and 390, stubbed feed).
  // The list (/explore), with `answer(n)` for its nth read.
  const openList = async (answer) => {
    let n = 0;
    const f = frontend({fetchImpl: (path) => (path.startsWith('/api/explore?') ? answer(++n) : response({}))});
    f.S.me.markets = MARKETS;
    f.location.pathname = '/explore'; f.location.search = '';
    await f.viewExplore(); await settle();
    return f;
  };
  const feed = (markets) => response({at: new Date().toISOString(), total: 41000, shown: markets.length, matched: markets.length, page: 0, per: 40, sort: 'v24', markets});
  const FAIL = () => response({error: 'Something went wrong on our side.'}, 500);
  const tickAll = async (f) => { for (const run of [...f.intervals.values()]) await run(); await settle(); };

  // A 15-minute row 40s from its close said "in under a minute", and the hot rail with it, a minute after the close:
  // the rows were worked out only on a good poll. The close clock rewrites them between polls, failing or not.
  test(`${name}: Explore's rows count down to closed between polls, even while the polls fail`, async () => {
    const row = {t: 'KXNBAGAME-26OCT26MINDEN-MIN', s: 'KXNBAGAME', ti: 'Minnesota at Denver Winner?', su: 'Minnesota', bid: .41, ask: .42, last: .41, v24: 3008, oi: 1100,
      ct: new Date(Date.now() + 40.5e3).toISOString()};
    const f = await openList((n) => (n === 1 ? feed([row]) : FAIL()));
    const chip = () => f.root.querySelector('#xrows [data-close]').textContent;
    assert.match(chip(), /^closes .* in under a minute$/i);
    f.shiftClock(60000); await tickAll(f);
    assert.match(chip(), /^closed \d\d:\d\d/i, 'past its close the row says closed');
    assert.doesNotMatch(chip(), /in under a minute/);
    f.clearTimers && f.clearTimers();
  });

  // A list that never loaded read "Last updated 30s ago, retrying" over "Markets didn't load": nothing had been updated.
  // The line stays hidden while the failed state shows and comes back with the list.
  test(`${name}: a list that never loaded doesn't say when it was last updated while its polls retry`, async () => {
    let ok = false;
    const row = {t: 'KXNBAGAME-26OCT26MINDEN-MIN', s: 'KXNBAGAME', ti: 'Minnesota at Denver Winner?', su: 'Minnesota', bid: .41, ask: .42, v24: 3008, oi: 1100, ct: null};
    const f = await openList(() => (ok ? feed([row]) : FAIL()));
    const note = () => f.root.querySelector('#xstale');
    assert.match(f.root.querySelector('#xbody').textContent, /Markets didn’t load/);
    for (let i = 0; i < 4; i++) { f.shiftClock(31000); await tickAll(f); }
    assert.ok(note().hidden || !note().textContent, `no stale line over a list that never loaded: "${note().textContent}"`);
    assert.match(f.root.querySelector('#xbody').textContent, /Markets didn’t load/);
    ok = true;
    for (let i = 0; i < 8 && !f.root.querySelector('#xrows'); i++) { f.shiftClock(15000); await tickAll(f); }
    assert.ok(f.root.querySelector('#xrows'), 'a later poll brings the list');
    assert.equal(note().hidden, false, 'the line is back for the list it now shows');
    assert.equal(note().textContent, '');
    f.clearTimers && f.clearTimers();
  });

  // A price under half a cent read "≈ 0% chance of Yes" and one over 99.5¢ "≈ 100%".
  test(`${name}: a market page's chance of Yes never reads 0% or 100% for a quoted price`, async () => {
    const chance = async (bid, ask) => (/([^\s>]+\u00a0\d+%) chance of Yes/.exec((await open(page({yes_bid: bid, yes_ask: ask, last: null}))).root.innerHTML) || [])[1];
    assert.equal(await chance('0.003', '0.005'), 'under\u00a01%');
    assert.equal(await chance('0.995', '0.998'), 'over\u00a099%');
    assert.equal(await chance('0.01', '0.02'), '≈\u00a02%');
    assert.equal(await chance('0.98', '0.99'), '≈\u00a099%');
    assert.equal(await chance('0.55', '0.57'), '≈\u00a056%');
  });

  // Audit 2026-11-01: a market page reads once and said "as of 09:11"; left open, nothing said the prices were old. Past
  // the feed's refresh a quiet line under the figures says how old they are, on the close clock's tick (no timer of
  // its own). A Kalshi read counts from when the page read it; the Explore snapshot from its own time.
  test(`${name}: a market page left open says its prices are old once they pass the feed's refresh`, async () => {
    const f = await open(page({ticker: 'KXFEDDECISION-26DEC-H0', series: 'KXFEDDECISION', title: 'Fed decision in Dec 2026?', sub: 'Hike 0bps',
      as_of: '2026-10-26T11:00:00Z', close_time: new Date(Date.now() + 30 * 86400e3).toISOString()}));
    const line = () => f.root.querySelector('#mk-price-stale');
    const timers = f.intervals.size;
    const tick = async () => { for (const run of [...f.intervals.values()]) await run(); await settle(); };
    assert.equal(line().textContent, '', 'fresh from Kalshi: nothing to say, though the server’s as_of reads days old to this clock');
    f.shiftClock(50000); await tick();
    assert.equal(line().textContent, '', 'inside the feed’s minute');
    f.shiftClock(240000); await tick();
    assert.equal(line().textContent, 'These prices are from 4 minutes ago and don’t refresh on this page. Reload it for the latest.');
    assert.equal(line().getAttribute('aria-live'), 'off', 'a quiet line: nothing failed');
    f.shiftClock(3 * 3600e3); await tick();
    assert.match(line().textContent, /^These prices are from 3 hours ago/);
    assert.equal(f.intervals.size, timers, 'no timer of its own');
    f.clearTimers && f.clearTimers();
    // The Explore snapshot (Kalshi unreachable) is old from the start, by its own time.
    const g = await open(page({snapshot: true, as_of: new Date(Date.now() - 7 * 60e3 - 5e3).toISOString()}));
    assert.match(g.root.querySelector('#mk-price-stale').textContent, /^These prices are from 7 minutes ago/);
    g.clearTimers && g.clearTimers();
    // A settled market shows its result, not a price: no line.
    const h = await open(page({status: 'settled', result: 'yes'}));
    assert.equal(h.root.querySelector('#mk-price-stale'), null);
    h.clearTimers && h.clearTimers();
  });
}
