from app import xvenue_run as xv


def test_catalog_drops_sports_and_compacts():
    evs = [dict(slug="fed-dec", title="Fed decision", tags=[{"slug": "economy", "label": "Economy"}],
                markets=[dict(question="Cut 25bp?", conditionId="0xa", clobTokenIds='["1","2"]', outcomes='["Yes","No"]',
                              outcomePrices='["0.7","0.3"]', endDate="2026-12-10T00:00:00Z", volumeNum=1000)]),
           dict(slug="nba-x", title="NBA", tags=[{"slug": "sports"}], markets=[dict(question="q", conditionId="0xb")])]
    pages = []

    def get(offset, **params):
        pages.append(offset)
        return evs if offset == 0 else []
    r = xv.catalog(dict(closed=True, max_pages=3), get_events=get, sleep=lambda s: None)
    assert r["stats"] == dict(pages=2, markets=1)
    row = r["files"]["catalog.json.gz"][0]
    assert row["condition_id"] == "0xa" and row["tokens"] == ["1", "2"] and row["tags"] == ["economy"]


def test_trades_window_and_paging():
    calls = []

    def get(url, params):
        calls.append(params["offset"])
        if params["offset"] == 0:
            return [dict(timestamp=1000 + i, price="0.5", size="10", side="BUY", outcome="Yes", outcomeIndex=0) for i in range(500)]
        return [dict(timestamp=50, price="0.4", size="1", side="SELL", outcome="No", outcomeIndex=1)]
    r = xv.trades(dict(markets=["0xa"], start_ts=100, end_ts=1200), get=get, sleep=lambda s: None)
    t = r["files"]["0xa.json.gz"]["trades"]
    assert calls == [0, 500] and len(t) == 201 and t[0]["ts"] == 1000 and r["stats"]["trades"] == 201
