"""History semantics, tool isolation and provider accounting. No model/network calls."""
import asyncio
import json

from httpx import ASGITransport, AsyncClient
import pytest

from app.core.config import Settings
from app.core.db import Database
from app.demo import load_demo
from app.main import create_app
from app.modules import assistant, assistant_provider as provider
from app.modules.analytics import Analysis, deviations, monitoring
from app.modules.assistant_tools import history_evidence
from tools import nmsctl


@pytest.fixture
def db(tmp_path):
    path = tmp_path/"history.db"
    load_demo(path)
    return Database(path)


START = "2026-10-13T09:00:00Z"
END = "2026-10-13T09:00:10Z"


def test_window_and_sources(db):
    a = Analysis(db)
    sample = a.read(START, END, "sample", 60)
    ping = sample["pings"][0]
    assert ping["now"]["loss"] == 60 and ping["now"]["rtt"] == 1.35
    assert (ping["now"]["n"], ping["now"]["good"], ping["now"]["replies"]) == (5, 5, 2)
    assert ping["previous"]["replies"] == 0
    assert ping["points"][1]["rtt"] is None and ping["points"][1]["loss"] == 100
    assert ping["points"][1]["replies"] == 0 and ping["points"][1]["good"] == 1
    assert ping["points"][9]["replies"] == 0
    assert ping["points"][9]["good"] == 0
    assert ping["previous"]["loss"] is None
    rate, = sample["rates"]
    assert rate["now"]["covered"] == 10 and rate["points"][9]["inbound"] == "125"
    assert rate["now"]["outbound"] == "250"
    assert rate["now"]["util_count"] == 1 and rate["points"][0]["util_count"] == 0
    assert len(sample["events"]) == 1
    assert a.read(START,END,"sample",60) is sample
    live = a.read(START,END,"live",60)
    assert not live["events"] and not live["rates"]
    assert not any(p["now"]["good"] for p in live["pings"])
    assert all(not r["last"] for r in monitoring(db,15)["devices"])
    assert a.read("2026-10-13T09:00:01Z",END,"sample",60)["rates"][0]["now"]["inbound"] is None
    privileged = history_evidence(sample,{"from":START,"to":END,"source":"sample"},[])
    assert "192.0.2" not in json.dumps(privileged)
    assert privileged["rates"][0]["now"]["outbound"] == 250


def test_big_counters_and_missing_reference(db):
    with db.connect() as c:
        c.execute("UPDATE metric_samples SET in_delta_bytes=?,in_util_pct=NULL,out_util_pct=NULL WHERE valid",
                  (str(2**64-1),))
    rate = Analysis(db).read(START, END, "sample", 1)["rates"][0]
    assert rate["now"]["inbound"] == str(2**64-1) and rate["now"]["util"] is None
    assert rate["now"]["util_count"] == 0


def test_bad_packet_counts_do_not_turn_into_loss_or_recovery(db):
    with db.connect() as c:
        for i, counts in enumerate([("bad", 0), (1.5, 0), (2, 1.5), (2**53, 0), (2, 3)]):
            c.execute("UPDATE ping_samples SET packets_sent=?,packets_received=? WHERE sampled_at=?",
                      (*counts, f"2026-10-13T09:00:0{i}Z"))
    data = Analysis(db).read(START, END, "sample", 10, replay=True)
    now = data["pings"][0]["now"]
    assert (now["n"], now["good"], now["replies"]) == (5, 0, 0)
    assert now["rtt"] is None and now["loss"] is None
    assert all(not frame["lost"] for frame in data["replay"]["frames"])


@pytest.mark.parametrize("rx,tx,expected", [("bad", 15, 15), (-1, float("inf"), None), (0, None, 0)])
def test_invalid_utilization_does_not_erase_valid_rates(db, rx, tx, expected):
    with db.connect() as c:
        c.execute("UPDATE metric_samples SET in_util_pct=?, out_util_pct=? WHERE valid=1", (rx, tx))
    analysis = Analysis(db)
    now = analysis.read(START, END, "sample", 1)["rates"][0]["now"]
    previous = analysis.read(END, "2026-10-13T09:00:20Z", "sample", 1)["rates"][0]["previous"]
    assert now == previous
    assert now["good"] == 1 and now["rate"] == 300
    assert now["util"] == expected and now["util_count"] == int(expected is not None)


def test_rtt_counts_samples_separately_from_loss_and_packet_totals(db):
    with db.connect() as c:
        c.execute("DELETE FROM ping_samples")
        rows = [(4, 4, 2), (2, 1, 0), (2, 0, 200), (2, 2, None), (2, 2, "bad"),
                (2, 2, -1), (2, 2, float("inf"))]
        c.executemany("""INSERT INTO ping_samples(device_id,target,sampled_at,query_status,
            packets_sent,packets_received,rtt_ms,data_source)
            VALUES ('sample-host-1','192.0.2.11',?,'ok',?,?,?,'sample')""",
            [(f"2026-10-13T09:00:0{i}Z", *row) for i, row in enumerate(rows)])
    a = Analysis(db)
    current = a.read(START, END, "sample", 10)["pings"][0]
    previous = a.read(END, "2026-10-13T09:00:20Z", "sample", 1)["pings"][0]["previous"]
    assert current["now"] == previous
    assert (previous["n"], previous["good"], previous["replies"]) == (7, 7, 2)
    assert (previous["sent"], previous["received"], previous["loss"]) == (16, 13, 18.75)
    assert previous["rtt"] == 1  # two RTT samples, irrespective of their packet counts
    assert [p["replies"] for p in current["points"]] == [1, 1] + [0]*8
    assert current["points"][2]["loss"] == 100 and current["points"][2]["rtt"] is None


@pytest.mark.parametrize("field,value", [
    ("invalid_reason", "counter_discontinuity"), ("valid", 2),
    ("in_delta_bytes", str(2**64)), ("out_delta_bytes", "-1"),
    ("out_delta_bytes", "1.5"), ("in_delta_bytes", "²"), ("in_delta_bytes", ""),
    ("in_rate_bps", "bad"), ("out_rate_bps", float("inf")),
    ("sampled_at", "2026-10-13T09:01:01Z"),
])
def test_inconsistent_intervals_remain_in_history_but_never_in_totals(db, field, value):
    with db.connect() as c:
        c.execute(f"UPDATE metric_samples SET {field}=? WHERE valid=1", (value,))
    end = "2026-10-13T09:02:00Z"
    analysis = Analysis(db)
    rate, = analysis.read(START, end, "sample", 1)["rates"]
    following, = analysis.read(end, "2026-10-13T09:04:00Z", "sample", 1)["rates"]
    for summary in (rate["now"], following["previous"]):
        assert (summary["n"], summary["good"], summary["covered"]) == (1, 0, 0)
        assert all(summary[key] is None for key in ("rx", "tx", "rate", "util", "inbound", "outbound"))
    assert rate["points"][0]["good"] == 0 and not rate["observations"]


def test_history_weights_by_valid_duration_and_includes_exactly_sixty_seconds(db):
    # Demo has a 10-second interval at 100 / 200 bit/s. Add one longer
    # interval with zero inbound traffic and no reference speed.
    end = "2026-10-13T09:01:10Z"
    with db.connect() as c:
        c.execute("""INSERT INTO metric_samples(interface_id,interval_start,sampled_at,valid,
            in_delta_bytes,out_delta_bytes,in_rate_bps,out_rate_bps,source_sample_ids,data_source)
            VALUES ('sample-router:1',?,?,1,'0','3000',0,400,'[]','sample')""", (END, end))
    analysis = Analysis(db)
    now = analysis.read(START, end, "sample", 2)["rates"][0]["now"]
    bucket = analysis.read(START, end, "sample", 1)["rates"][0]["points"][0]
    previous = analysis.read(end, "2026-10-13T09:02:20Z", "sample", 2)["rates"][0]["previous"]
    for item in (now, bucket, previous):
        assert (item["good"], item["covered"], item["inbound"], item["outbound"]) == (2, 70, "125", "3250")
        assert (item["rx"], item["tx"], item["rate"], item["util"]) == (1000/70, 26000/70, 27000/70, 0.0002)
    assert now["util_count"] == 1


def _add_intervals(db, *intervals, interface="sample-router:1"):
    with db.connect() as c:
        c.executemany("""INSERT INTO metric_samples(interface_id,interval_start,sampled_at,valid,
            in_delta_bytes,out_delta_bytes,in_rate_bps,out_rate_bps,source_sample_ids,data_source)
            VALUES (?,?,?,?,'50','80',40,64,'[]','sample')""",
            [(interface, f"2026-10-13T09:00:{a:02}Z", f"2026-10-13T09:00:{b:02}Z", valid)
             for a, b, valid in intervals])


@pytest.mark.parametrize("a,b", [(0, 10), (3, 5), (8, 12)])
def test_overlap_hidden_by_a_gap_fails_in_either_period(db, a, b):
    # The demo spans (0,10]. (8,12] ends in a different bucket.
    _add_intervals(db, (a, b, 1))
    analysis = Analysis(db)
    middle, finish = "2026-10-13T09:00:20Z", "2026-10-13T09:00:40Z"
    for start, end in ((START, middle), (middle, finish)):
        with pytest.raises(TimeoutError, match="重叠"):
            analysis.read(start, end, "sample", 2)


def test_adjacent_periods_exclude_straddling_and_invalid_rows(db):
    _add_intervals(db, (7, 12, 1), (10, 20, 1), (11, 14, 0))
    rate, = Analysis(db).read(END, "2026-10-13T09:00:20Z", "sample", 2)["rates"]
    assert rate["previous"]["covered"] == rate["now"]["covered"] == 10
    assert rate["previous"]["inbound"] == "125" and rate["now"]["inbound"] == "50"
    assert (rate["now"]["good"], rate["now"]["n"]) == (1, 3)


def test_simultaneous_samples_on_distinct_interfaces_are_independent(db):
    with db.connect() as c:
        c.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
            VALUES ('sample-router:2','sample-router',2,'ok','sample')""")
    _add_intervals(db, (0, 10, 1), interface="sample-router:2")
    rates = Analysis(db).read(START, END, "sample", 2)["rates"]
    assert [(r["now"]["covered"], r["now"]["inbound"]) for r in rates] == [(10, "125"), (10, "50")]


def test_overlap_blocks_history_replay_with_503(db):
    _add_intervals(db, (0, 10, 1))
    app = create_app(Settings(db_path=db.path))

    async def run():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            response = await api.get("/api/v1/analysis", params={
                "from": START, "to": END, "source": "sample", "replay": True})
            assert response.status_code == 503 and "重叠" in response.text

    asyncio.run(run())


def test_anomalies_are_observations_only():
    points = [dict(n=1,good=int(x is not None),slot=i,rtt=x) for i,x in
              enumerate([1]*8+[8,10,20,None,40,1,1])]
    assert [p["consecutive"] for p in deviations(points,True)] == [1,2,3,1]
    assert not list(deviations(points[:7], True))


def test_missing_rtt_breaks_only_the_rtt_streak():
    points = [dict(n=2, good=2, replies=2, slot=i, rtt=1, loss=0) for i in range(8)]
    points += [dict(n=2, good=2, replies=n, slot=i, rtt=30, loss=50)
               for i, n in enumerate([2, 1, 2], 8)]
    anomalies = list(deviations(points, True))
    assert [(p["slot"], p["consecutive"]) for p in anomalies if p["metric"] == "rtt"] == [(8, 1), (10, 1)]
    assert [p["consecutive"] for p in anomalies if p["metric"] == "loss"] == [1, 2, 3]


def test_missing_reference_skips_utilization_deviation_only():
    points = [dict(n=2, good=2, util_count=2, slot=i, util=1, rate=10) for i in range(8)]
    points.append(dict(n=2, good=2, util_count=1, slot=8, util=80, rate=2_000_000))
    assert [p["metric"] for p in deviations(points, False)] == ["rate"]


def test_stream_usage_both_protocols():
    reply = provider._ChatReply("fixture-private-key","test.invalid",None)
    reply.feed(b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n'
               b'data: {"choices":[],"usage":{"prompt_tokens":28,"completion_tokens":6,"prompt_cache_hit_tokens":12}}\n'
               b'data: [DONE]\n')
    assert reply.finish()=="ok"
    assert reply.usage == {"input":28,"output":6,"cached":12}
    assert provider._usage({"input_tokens":1,"output_tokens":-1}) is None
    assert provider._usage({"input_tokens":1,"output_tokens":1,"input_tokens_details":{"cached_tokens":2}}) is None
    result = provider._ResponsesReply("fixture-private-key","test.invalid",None)
    result.feed(json.dumps({"status":"completed","output":[{"type":"message","role":"assistant","content":[
        {"type":"output_text","text":"done"}]}],"usage":{"input_tokens":10,"input_tokens_details":{"cached_tokens":4},
        "output_tokens":7}}).encode())
    assert result.finish()=="done" and result.usage == {"input":10,"output":7,"cached":4}


def test_cli_and_assistant_share_window():
    cmd = next(c for c in nmsctl.COMMANDS if c.name=="analysis")
    assert cmd.path == "/api/v1"+assistant.ANALYSIS
    assert nmsctl.window_query is assistant.window_query
    assert assistant._history_window("2026-10-13 17:00 到 2026-10-13 17:00:10",{}) == {"from":START,"to":END}
    with pytest.raises(provider.ProviderError):
        assistant._history_window("过去32天",{})


def test_ask_history_no_mutations(db, monkeypatch):
    sent=[]
    monkeypatch.setenv("NMS_API_TOKEN","fixture-dash-admin")
    def fake(endpoint,key,model,messages,**kwargs):
        sent.append(messages[-1]["content"])
        provider.meter.get().append({"input":30,"cached":1,"output":17})
        return "就绪"
    monkeypatch.setattr(provider,"complete",fake)
    app=create_app(Settings(db_path=db.path,enable_live=False,poll_interval_s=0))
    async def run():
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app),base_url="http://test") as api:
                for query in ({"source":"other"},{"slots":0},{"to":"2027-01-01T00:00:00Z"}):
                    res=await api.get("/api/v1/analysis",params={"from":START,"to":END,**query})
                    assert res.status_code==422
                assert (await api.get("/api/v1/monitoring")).json()["data"]["runs"]==0
                async def ask(question,**extra):
                    res=await api.post("/api/v1/assistant/ask",headers={"X-Admin-Token":"fixture-dash-admin"},
                        json={"provider":"official","api_key":"fixture-provider-key","question":question,**extra})
                    assert res.status_code==200,res.text
                    return res.json()["data"]
                d=await ask("复盘 sample-host-1 事件 #1，分析当前时段的曲线和配置变化",
                    history_window={"from":START,"to":END,"source":"sample"})
                assert d["chart"]["query"]["from"]==START and not d["actions"]
                facts=json.loads(sent[-1])["本轮只读证据"]
                assert facts["history"]["pings"][0]["now"]["loss"]==60
                assert facts["history"]["events"][0]["id"]==1
                assert d["usage"]==dict(input=30,output=17,cached=1,calls=1,missing=0)
                d=await ask("画出三台主机近 24 小时的 Ping 曲线")
                assert d["chart"]["targets"]==["host-1","host-2","host-3"]
                d=await ask("host-2 今天有点慢，帮我排查")
                assert d["chart"]["diagnose"] and not d["actions"]
                assert "operations" in json.loads(sent[-1])["本轮只读证据"]
                d=await ask("默认只读 SNMP 风险是老师要求的吗")
                assert "未经教师授权" in sent[-1]
                assert all("192.0.2." not in item and "fixture-" not in item for item in sent)
                assert db.row("SELECT COUNT(*) n FROM collector_runs")["n"]==0
    asyncio.run(run())
