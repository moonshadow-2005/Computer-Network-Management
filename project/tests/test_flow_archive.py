"""All data is fabricated here. No listener, real flow export or external API is used."""
import asyncio
from ipaddress import ip_address
import json
import sqlite3
import struct

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.modules.flow_archive import Decoder, archive_report, demo_packets, import_packets
from tools.import_flows import main

START, END = "2026-10-13T09:00:00Z", "2026-10-13T09:00:13Z"
V5, _, V9, V10 = demo_packets()


def read(path, start=START, end=END):
    return archive_report(path, "sample", {}, start, end)


def write(path, *packets):
    return import_packets(path, packets, source="sample", boundary="demo")


def test_demo_cli_repeat_and_time_boundaries(tmp_path, capsys):
    path = tmp_path / "activity.sqlite"
    for added, duplicates in ((3, 1), (0, 4)):
        assert main(["--archive", str(path), "--demo"]) == 0
        stats = json.loads(capsys.readouterr().out)
        assert (stats["added"], stats["duplicates"]) == (added, duplicates)
    r = read(path)
    assert r["items"] == read(None)["items"]
    assert [(p["src"], p["dst"], p["bytes"]) for p in r["items"]] == [
        ("S1", "S3", "300000"), ("S1", "S2", "125000"), ("S2", "S1", "75000")]
    assert {x["name"]: x["bytes"] for x in r["archive"]["transports"]} == {"TCP":"425000", "UDP":"75000"}
    assert r["archive"]["latest"]["duplicates"] == 4
    assert not r["archive"]["in_memory"]
    assert read(path, end="2026-10-13T09:00:04Z")["items"] == [r["items"][1]]
    cropped = read(path, "2026-10-13T09:00:03Z", "2026-10-13T09:00:10Z")
    assert cropped["items"] == [r["items"][2]]
    assert cropped["counts"]["outside"] == 2
    assert not read(path, start="2026-10-13T09:00:12Z")["items"]


def test_collisions_and_incomplete_batches_rollback(tmp_path):
    path = tmp_path / "a"
    write(path, V5)
    conflict = bytearray(V5)
    conflict[47] ^= 1
    with pytest.raises(ValueError, match="记录不一致"):
        write(path, V9, bytes(conflict))
    with pytest.raises(ValueError):
        write(path, V10, V9[:-1])
    assert read(path)["counts"]["used"] == 1
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM imports").fetchone()[0] == 1
    with pytest.raises(ValueError, match="观察边界"):
        import_packets(path, [V5], source="sample", boundary="other")
    with pytest.raises(TimeoutError):
        archive_report(path, "live", {}, START, END)


@pytest.mark.parametrize("packet", [b"", b"\0\3", V5[:-1], V5[:23]+b"\1"+V5[24:],
                                     V9[:3]+b"\3"+V9[4:], V9[:30], V10[:-1],
                                     V10[:26]+b"\xff\xff"+V10[28:], V10[:-1]+b"\1"])
def test_bad_message_creates_no_archive(tmp_path, packet):
    path = tmp_path / "a"
    with pytest.raises(ValueError):
        write(path, packet)
    assert not path.exists()


def ipfix(sets, domain=4):
    return struct.pack("!HHIII", 10, 16+len(sets), 1850000000, 10, domain) + sets


def test_templates_scoped_withdrawal_ipv6_and_uint64(tmp_path):
    fields = [(27,16), (28,16), (1,8), (150,4), (151,4)]
    tpl = struct.pack("!HHHH", 2, 28, 300, 5) + b"".join(struct.pack("!HH", *item) for item in fields)
    record = struct.pack("!HH16s16sQII", 300, 52, ip_address("2001:db8::1").packed,
                         ip_address("2001:db8::2").packed, 2**64-1, 1791882001, 1791882002)
    decoder = Decoder()
    assert not list(decoder.packet(ipfix(tpl)))
    assert list(decoder.packet(ipfix(record)))[0].octets == 2**64 - 1
    with pytest.raises(ValueError, match="模板"):
        list(decoder.packet(ipfix(record, domain=9)))
    assert not list(decoder.packet(ipfix(struct.pack("!4H", 2, 8, 300, 0))))
    with pytest.raises(ValueError, match="模板"):
        list(decoder.packet(ipfix(record)))
    path = tmp_path / "v6"
    write(path, ipfix(tpl), ipfix(record))
    with pytest.raises(ValueError, match="模板"):
        write(path, ipfix(record))
    assert read(path)["items"][0]["bytes"] == str(2**64 - 1)


def test_offline_whitelist_and_source_isolation(tmp_path):
    path = tmp_path / "authorized-test"
    options = dict(boundary="synthetic", source="live", allowed=["R1", "R2"])
    pair = ip_address("192.168.0.1").packed + ip_address("192.168.0.2").packed
    packet = V5[:24] + pair + V5[32:]
    stats = import_packets(path, [V5, packet, packet[:28]+pair[:4]+packet[32:]], **options)
    assert (stats["added"], stats["unknown"], stats["internal"]) == (1, 1, 1)
    assert pair not in path.read_bytes()
    assert archive_report(path, "live", {"a":"R1","b":"R2"}, START, END)["items"][0]["bytes"] == "125000"
    with pytest.raises(ValueError, match="独立实网归档"):
        import_packets(path, [V10], **options)
    with pytest.raises(ValueError, match="观察边界"):
        import_packets(path, [packet], **dict(options, allowed=["R1", "R3"]))
    with pytest.raises(ValueError, match="来源"):
        write(path, V5)
    with pytest.raises(TimeoutError):
        read(path)


def test_http_replay_separate_from_unconfigured_flows(tmp_path):
    async def run():
        app = create_app(Settings(db_path=tmp_path/"store"))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                async def query(kind, source, status=200):
                    response = await client.get("/api/v1/traffic/matrix", params={
                        "from": START, "to": END, "kind":kind, "source":source})
                    assert response.status_code == status
                    return response.json().get("data")
                result = await query("replay", "sample")
                assert not result["network_total_available"] and result["archive"]["in_memory"]
                assert "192.0.2." not in json.dumps(result)
                assert not (await query("flows", "live"))["configured"]
                await query("replay", "live", 422)
                await query("flows", "sample", 422)
    asyncio.run(run())
