"""Meter real client code with synthetic replies. Never open a network socket."""
from dataclasses import asdict
import socket
import sqlite3

import pytest

from app.collectors import snmp
from app.core.config import Settings
from app.core.db import Database
from app.service import CollectorService, SYS_UPTIME


def test_inventory_meter_accepts_only_matching_replies(monkeypatch):
    key = snmp.parse_oid(SYS_UPTIME)
    binding = snmp._tlv(0x30, snmp._oid(key) + snmp._integer(7))
    pdu = snmp._tlv(0xA2, snmp._integer(1) + snmp._integer(0)*2 + snmp._tlv(0x30, binding))
    response = snmp._tlv(0x30, snmp._integer(1) + snmp._tlv(0x04, b"test-only") + pdu)
    addr = "192.0.2.1"
    out = []
    mode = "valid"

    class Socket:
        def __init__(self, *_): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def settimeout(self, *_): pass

        def sendto(self, data, peer):
            assert peer == (addr, 161)
            if mode == "failed":
                raise OSError()
            out.append(len(data))
            return len(data)

        def recvfrom(self, *_):
            if mode == "timeout":
                raise socket.timeout()
            if mode == "invalid":
                return response[:-2], (addr, 161)
            if mode == "wrong":
                return response, (addr, 162)
            return response, (addr, 161)

    monkeypatch.setattr(snmp.socket, "socket", Socket)
    monkeypatch.setattr(snmp.secrets, "randbelow", lambda _: 0)
    client = snmp.SnmpClient("test-only")
    client.meter = snmp.InventoryMeter()
    assert client.get(addr, key).value == 7
    assert client.get_many(addr, [SYS_UPTIME])[0].value == 7
    assert client.get_bulk(addr, key[:-1])[0].value == 7
    for mode in ("invalid", "wrong", "timeout", "failed"):
        with pytest.raises(snmp.SnmpError):
            client.get(addr, key)
    assert asdict(client.meter) == dict(sent=sum(out), received=3*len(response), requests=6, replies=3)


@pytest.fixture
def collector(tmp_path, monkeypatch):
    db = Database(tmp_path / "private.sqlite3")
    db.initialize()
    service = CollectorService(db, Settings(enable_live=True, snmp_community="test-only"))
    monkeypatch.setattr(service, "_host", lambda _: {"status": "ok"})
    monkeypatch.setattr(service, "_local_interfaces", lambda _: True)

    def router(client, device):
        if client.meter:
            client.meter.sent, client.meter.requests = 100, 1
            client.meter.accepted(150)
        return {"status": "ok"}

    monkeypatch.setattr(service, "_router", router)
    return service


def test_retried_final_commit_is_atomic_and_idempotent(collector):
    db = collector.database
    with db.connect() as c:
        c.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON inventory_traffic
                     BEGIN SELECT RAISE(ABORT,'test interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        collector.run_once()
    assert not db.rows("SELECT * FROM inventory_traffic")
    assert db.row("SELECT state FROM collector_runs")["state"] == "running"
    with db.connect() as c:
        c.execute("DROP TRIGGER interrupt")
    for _ in range(2):
        collector._finish_pending_run()
    assert db.row("SELECT state FROM collector_runs")["state"] == "succeeded"
    assert db.row("SELECT count(*) AS n,sum(sent) AS tx,sum(received) AS rx FROM inventory_traffic") == {
        "n": 10, "tx": 1000, "rx": 1500}
    assert "_traffic" not in db.row("SELECT details FROM collector_runs")["details"]
    assert db.row("PRAGMA quick_check")["quick_check"] == "ok"


def test_single_target_unverified_dev_and_samples_cannot_be_attributed(collector, monkeypatch):
    db = collector.database
    collector.run_once("r-0-1")
    with monkeypatch.context() as patch:
        patch.setattr(collector, "_local_interfaces", lambda _: False)
        collector.run_once()
    with db.connect() as c:
        c.execute("UPDATE devices SET data_source='sample' WHERE device_id='dev'")
    collector.run_once()
    assert not db.rows("SELECT * FROM inventory_traffic")


def test_timeout_keeps_only_transmitted_bytes(collector, monkeypatch):
    def timeout(client, device):
        client.meter.sent, client.meter.requests = 36, 1
        raise snmp.SnmpError("SNMP query timed out")

    monkeypatch.setattr(collector, "_router", timeout)
    assert collector.run_once()["state"] == "partial"
    assert collector.database.row("SELECT count(*) AS n,sum(sent) AS tx,sum(received) AS rx FROM inventory_traffic") == {
        "n": 10, "tx": 360, "rx": 0}
