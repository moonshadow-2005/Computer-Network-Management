"""The same SQLite evidence drives the playback map, diagnostic hints and AI."""
import json

from app.core.db import Database
from app.demo import load_demo
from app.modules.analytics import Analysis
from app.modules.assistant_tools import replay_evidence
from app.modules.discovery import store_inventory
from app.modules.fault_config import record_ping
from app.modules.reliability import SCHEMA, NODES
from app.modules.iperf_drill import KEY
from app.modules import assistant

START, END = "2026-12-26T12:00:00Z", "2026-12-26T12:03:00Z"


def populate(db):
    db.initialize()
    with db.connect() as c:
        c.executescript(SCHEMA)
        for spec in NODES:
            device = spec["device_id"]
            if device == "dev":
                continue
            for a in spec["addresses"]:
                c.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                       VALUES(?,?,?,'ok','live')""", (f"{device}:{a['if_index']}",device,a["if_index"]))
    for spec in NODES:
        device=spec["device_id"]
        if device!="dev":
            rows=[dict(a,interface_id=f"{device}:{a['if_index']}", network="192.168.0.0/24")
                  for a in spec["addresses"]]
            store_inventory(db,device,START,rows)
        for minute in range(3):
            lost = device in ("r-0-5","host-2","r-2-2") and minute==1
            for sec in (5,20,35):
                record_ping(db,device,spec["address"],f"2026-12-26T12:0{minute}:{sec:02d}Z",
                    dict(query_status="ok",packets_sent=2,packets_received=0 if lost else 2,
                         loss_pct=100 if lost else 0,rtt_ms=None if lost else 0.5,error=None))
    with db.connect() as c:
        c.execute("""INSERT INTO reachability_marks SELECT event_id,'2026-12-26T12:01:05Z',
                  first_seen FROM events""")
        c.execute("UPDATE events SET acknowledged_at='2026-12-26T12:01:45Z'")
        c.execute("INSERT INTO reachability_gaps VALUES(77,?, ?, 75)", (START,"2026-12-26T12:01:15Z"))
        c.execute("INSERT INTO metadata VALUES(?,?)", (KEY,json.dumps([dict(state='restored',id='0'*32,history=[
            dict(at="2026-12-26T12:01:42Z",state="restored",message="private")])])))


def test_replay_boundaries_and_evidence(tmp_path):
    db=Database(tmp_path/"db")
    populate(db)
    store_inventory(db,"r-0-5","2026-12-26T12:02:00Z",[],status="partial")
    analysis=Analysis(db)
    assert "replay" not in analysis.read(START,END,"live",3)
    data=analysis.read(START,END,"live",3,replay=True)
    track=data["replay"]
    a,b,c=track["frames"]
    assert a["layout"]==b["layout"]!=c["layout"] and c["missing"]==["R5"]
    assert not a["lost"] and not c["lost"] and set(b["lost"])=={"R5","R6","R7"}
    assert b["diagnosis"]["candidates"][0]["node"]=="R5" and not b["diagnosis"]["reference"]
    assert {m["kind"] for m in track["markers"]}=={"event","confirmed","loss","ack","recovery","gap","exercise"}
    assert all(m["slot"]==(2 if m["kind"]=="recovery" else 1) for m in track["markers"])
    assert not any(l["node"]=="R5" for l in track["layouts"][c["layout"]])
    facts=replay_evidence(data,["host-2"])
    assert facts["loss_transitions"][0]["slot"]==1 and facts["incomplete_frames"]==1
    assert "192.168." not in json.dumps(facts) and "private" not in json.dumps(facts)
    assert not replay_evidence(data,["host-3"])["loss_transitions"]
    assert not analysis.read(START,END,"sample",3,replay=True)["replay"]["markers"]


def test_new_address_never_applied_backwards_and_missing_not_zero(tmp_path):
    db=Database(tmp_path/"db")
    populate(db)
    store_inventory(db,"host-2","2026-12-26T12:01:00Z",[dict(interface_id="host-2:3",if_index=3,
        address="192.168.2.41",mask="255.255.255.252",network="192.168.2.40/30")])
    with db.connect() as c:
        c.execute("UPDATE ping_samples SET query_status='error' WHERE device_id='host-2' AND sampled_at='2026-12-26T12:01:20Z'")
    track=Analysis(db).read(START,END,"live",3,replay=True)["replay"]
    def nets(i):
        return {l["network"] for l in track["layouts"][track["frames"][i]["layout"]] if l["node"]=="R6"}
    assert nets(0)=={"192.168.2.0/30","192.168.2.4/30"} and nets(1)=={"192.168.2.40/30"}
    assert "R6" not in track["frames"][1]["lost"]
    stale=Analysis(db).read(END,"2026-12-26T12:06:00Z","live",1,replay=True)["replay"]["frames"][0]
    assert len(stale["missing"])==10 and not stale["lost"] and stale["diagnosis"] is None


def test_ask_combines_history_and_live_without_mutation(tmp_path,monkeypatch):
    db=Database(tmp_path/"db")
    populate(db)
    evidence=[]
    def complete(*args,**kw):
        evidence.append(json.loads(args[3][-1]["content"]))
        return "已核对"
    monkeypatch.setattr(assistant.provider,"complete",complete)
    def read(url):
        if url.startswith("/analysis?"):
            assert "replay=true" in url
            return Analysis(db).read(START,END,"live",3,replay=True)
        if url=="/monitor/reliability":
            return dict(heartbeat=dict(state="stale"),groups=[dict(summary="private")])
        raise ValueError("no other evidence")
    payload=dict(provider="official",api_key="fixture-key-for-test",question="全网综合诊断，复盘当前时段的关联告警",
                 history_window={"from":START,"to":END,"source":"live"})
    result=assistant.submit("ask",json.dumps(payload).encode(),read).result(timeout=10)
    facts=evidence[-1]["本轮只读证据"]
    assert facts["incidents"]["state"]=="stale" and not facts["incidents"]["groups"]
    assert facts["history"]["replay"]["loss_transitions"][0]["diagnosis"]["kind"]=="shared_path"
    assert not result["actions"] and "private" not in json.dumps(facts)
    assert "192.168." not in json.dumps(facts)
    assert not assistant.permitted_read("/remediation") and not assistant.permitted_read("/monitor/reliability/write")


def test_sample_uses_only_sample_nodes(tmp_path):
    path=tmp_path/"sample"
    load_demo(path)
    track=Analysis(Database(path)).read("2026-10-13T08:59:45Z","2026-10-13T09:00:45Z",
                                        "sample",60,replay=True)["replay"]
    assert len(track["nodes"])==3 and all(n["node"].startswith("sample-") for n in track["nodes"])
    assert [m["kind"] for m in track["markers"] if m["number"]==1][:2]==["event","recovery"]


def test_independent_signals_and_real_collector_archive_are_projected(tmp_path):
    from app.modules.security import _policy_risk
    db=Database(tmp_path/"db")
    populate(db)
    with db.connect() as c:
        for rule in ("snmp_unreachable","critical_service_closed_tcp_5555","ip_address_conflict_192.168.2.1",
                     "snmp_uptime_reset","route_change","sustained_latency","sustained_jitter",
                     "snmp_common_default_read_access"):
            _policy_risk(c,"host-2",rule,START,True,{"private":"unsafe"},"live")
            _policy_risk(c,"host-2",rule,"2026-12-26T12:02:00Z",False,{},"live")
        c.executescript("""
          CREATE TABLE remediation_jobs(id TEXT, kind TEXT, doc TEXT);
          CREATE TABLE remediation_log(seq INTEGER,job_id TEXT,at REAL,state TEXT);
          INSERT INTO remediation_jobs VALUES('a','collector','{"lab":false}'),('b','collector','{"lab":true}');
          INSERT INTO remediation_log VALUES(1,'a',strftime('%s','2026-12-26T12:01:45Z'),'succeeded'),
             (2,'b',strftime('%s','2026-12-26T12:01:45Z'),'failed');
        """)
    data=Analysis(db).read(START,END,"live",3,replay=True)
    marks=data["replay"]["markers"]
    assert len([m for m in marks if m["kind"]=="risk_created"])==7
    assert len([m for m in marks if m["kind"]=="risk_resolved"])==7
    assert [m["number"] for m in marks if m["kind"]=="collector"]==[1]
    assert "192.168." not in json.dumps(marks) and "unsafe" not in json.dumps(marks)
