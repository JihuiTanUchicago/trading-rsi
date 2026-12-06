from app import xvenue_run as xv


def test_catalog_drops_sports_and_compacts():
    from data_pipeline import polymarket as pm
    evs = [dict(slug="fed-dec", title="Fed decision", tags=[{"slug": "economy", "label": "Economy"}],
                markets=[dict(question="Cut 25bp?", conditionId="0xa", clobTokenIds='["1","2"]', outcomes='["Yes","No"]',
                              outcomePrices='["0.7","0.3"]', endDate="2026-12-10T00:00:00Z", volumeNum=1000)]),
           dict(slug="nba-x", title="NBA", tags=[{"slug": "sports"}], markets=[dict(question="q", conditionId="0xb")])]
    calls = []

    def get(offset, **params):
        calls.append((params["tag_slug"], params["end_date_min"], offset))
        if params["tag_slug"] == "politics":
            raise pm.HttpError("u", 422, "offset too large")
        return evs
    r = xv.catalog(dict(closed=True, end_date_min="2026-12-01", end_date_max="2026-12-15", window_days=7,
                        tags=["economy", "politics"]), get_events=get, sleep=lambda s: None)
    assert r["stats"]["markets"] == 1 and r["stats"]["cut_queries"] == 2 and r["stats"]["calls"] == 2
    assert {c[1] for c in calls} == {"2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z"}
    row = r["files"]["catalog.json.gz"][0]
    assert row["condition_id"] == "0xa" and row["tokens"] == ["1", "2"] and row["tags"] == ["economy"]


def test_trades_window_and_cursor_paging():
    calls = []

    def get(url, params):
        calls.append(params.get("cursor"))
        assert url.endswith("/v2/trades") and params["condition"] == "0xa" and "offset" not in params and "market" not in params
        if params.get("cursor") is None:
            return {"data": [dict(timestamp=1000 + i, price=0.5, size=10, side="BUY", outcome="Yes", outcome_index=0, token_id="t1")
                             for i in range(500)], "pagination": {"next_cursor": "c2"}}
        return {"data": [dict(timestamp=50, price=0.4, size=1, side="SELL", outcome="No", outcome_index=999)],
                "pagination": {"next_cursor": "c3"}}
    r = xv.trades(dict(markets=["0xa"], start_ts=100, end_ts=1200), get=get, sleep=lambda s: None)
    t = r["files"]["0xa.json.gz"]["trades"]
    assert calls == [None, "c2"] and len(t) == 201 and t[0]["ts"] == 1000 and t[0]["asset"] == "t1" and t[0]["oi"] == 0
    assert r["stats"]["trades"] == 201


def test_process_records_failure_and_continues(monkeypatch):
    import json as _json
    store = {"research-watch/xvenue/requests/a.json": _json.dumps({"mode": "catalog"}).encode(),
             "research-watch/xvenue/requests/b.json": _json.dumps({"mode": "nope"}).encode()}

    class S3:
        def get_paginator(self, _):
            class P:
                def paginate(self_, **kw):
                    return [{"Contents": [{"Key": k, "LastModified": i} for i, k in enumerate(sorted(store)) if k.startswith(kw["Prefix"])]}]
            return P()

        def head_object(self, Bucket, Key):
            if Key not in store:
                raise KeyError(Key)

        def get_object(self, Bucket, Key):
            class B:
                def read(self_):
                    return store[Key]
            return {"Body": B()}

        def put_object(self, Bucket, Key, Body, **kw):
            store[Key] = Body

    def boom(req):
        raise RuntimeError("gamma down")
    monkeypatch.setattr(xv, "catalog", boom)
    done = xv.process(S3(), log=lambda *a: None)
    assert done == ["b"]
    assert _json.loads(store["research-watch/xvenue/status/a.json"])["state"] == "failed"
    assert "research-watch/xvenue/done/a.json" not in store and "research-watch/xvenue/done/b.json" in store


def test_trades_falls_back_to_a_query_shape_that_works_and_keeps_error_samples():
    from data_pipeline import polymarket as pm

    def get(url, params):
        if params["condition"] == "0xbad":
            raise pm.HttpError(url, 400, "bad market")
        if params.get("takerOnly"):
            raise pm.HttpError(url, 400, "takerOnly not allowed")
        return {"data": [dict(timestamp=150, price=0.5, size=1, side="BUY", outcome="Yes", outcome_index=999)],
                "pagination": {"next_cursor": None}}
    r = xv.trades(dict(markets=["0xa", "0xbad"], start_ts=100, end_ts=200), get=get, sleep=lambda s: None)
    assert r["stats"]["markets"] == 1 and r["stats"]["errors"] == 1 and r["stats"]["trades"] == 1
    assert r["files"]["0xa.json.gz"]["params"] == {"limit": 500} and r["files"]["0xa.json.gz"]["trades"][0]["oi"] is None
    assert "bad market" in r["stats"]["error_samples"][0]


def test_probe_only_fetches_polymarket_hosts():
    got = []
    r = xv.probe(dict(urls=["https://docs.polymarket.com/x", "https://evil.example.com/y", "http://docs.polymarket.com/z"]),
                 fetch=lambda u: (got.append(u), (200, "ok"))[1], sleep=lambda s: None)
    assert got == ["https://docs.polymarket.com/x"] and r["stats"] == {"urls": 3, "ok": 1}


def test_probe_posts_json_to_allowed_settle_sources():
    got = []

    def fetch(url, method="GET", body=None):
        got.append((url, method, body))
        return 200, "{}"
    r = xv.probe(dict(urls=[{"url": "https://charts.youtube.com/youtubei/v1/browse", "method": "POST", "json": {"a": 1}},
                            {"url": "https://rollcall.com/x", "method": "DELETE"}]), fetch=fetch, sleep=lambda s: None)
    assert got == [("https://charts.youtube.com/youtubei/v1/browse", "POST", {"a": 1})] and r["stats"] == {"urls": 2, "ok": 1}
