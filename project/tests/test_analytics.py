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
    assert ping["points"][1]["rtt"] is None and ping["points"][1]["loss"] == 100
    assert ping["points"][9]["good"] == 0
    assert ping["previous"]["loss"] is None
    rate, = sample["rates"]
    assert rate["now"]["covered"] == 10 and rate["points"][9]["inbound"] == "125"
    assert rate["now"]["outbound"] == "250"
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


def test_anomalies_are_observations_only():
    points = [dict(n=1,good=int(x is not None),slot=i,rtt=x) for i,x in
              enumerate([1]*8+[8,10,20,None,40,1,1])]
    assert [p["consecutive"] for p in deviations(points,True)] == [1,2,3,1]
    assert not list(deviations(points[:7], True))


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
