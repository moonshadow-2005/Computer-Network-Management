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


def ipfix(sets, domain=4, sequence=10, exported=1850000000):
    return struct.pack("!HHIII", 10, 16+len(sets), exported, sequence, domain) + sets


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


# RFC 5103 uses the same IE numbers under the reverse PEN. Keep these wire
# fixtures independent of the decoder's field table and synthetic demo.
IPV4_PAIR = ip_address("192.0.2.1").packed + ip_address("192.0.2.2").packed
FORWARD = [(8, 4), (12, 4), (1, 4), (4, 1), (150, 4), (151, 4)]
FORWARD_DATA = IPV4_PAIR + struct.pack("!IBII", 125_000, 6, 1791882001, 1791882007)


def ipfix_sets(fields, records, tid=300):
    specs = b"".join(struct.pack("!HH", *field) if len(field) == 2
                     else struct.pack("!HHI", 0x8000 | field[0], *field[1:]) for field in fields)
    template = struct.pack("!4H", 2, 8 + len(specs), tid, len(fields)) + specs
    return template + struct.pack("!2H", tid, 4 + len(records)) + records


def test_ipfix_template_lifetime_prevents_direction_reversal(tmp_path):
    path = tmp_path / "ordered.sqlite"
    sets = ipfix_sets(FORWARD, FORWARD_DATA)
    split = struct.unpack_from("!H", sets, 2)[0]
    template, data = sets[:split], sets[split:]
    swapped = ipfix_sets([FORWARD[1], FORWARD[0], *FORWARD[2:]], FORWARD_DATA)[:split]
    withdraw = struct.pack("!4H", 2, 8, 300, 0)
    now = 1791882012
    original = ipfix(template, exported=now)
    changed = ipfix(swapped, exported=now + 2)
    earlier = ipfix(data, exported=now + 1)
    later = ipfix(data, exported=now + 3)
    retired = ipfix(withdraw, exported=now + 2)

    # An identical refresh must not shorten the original validity interval.
    write(path, original, ipfix(template, exported=now + 2), ipfix(data, sequence=9, exported=now + 1))
    previous = read(path)
    assert previous["items"] == [dict(src="S1", dst="S2", bytes="125000", samples=1)]
    for invalid in [(changed, earlier), (original, changed, later),
                    (original, retired, changed, earlier), (original, later, retired),
                    (original, retired, original, later)]:
        with pytest.raises(ValueError, match="模板"):
            write(path, V5, *invalid)
        assert read(path) == previous

    # Withdrawal permits explicit reuse, scoped to just this domain.
    write(path, original, ipfix(template, domain=8, exported=now), retired,
          changed, later, ipfix(data, domain=8, exported=now + 3))
    totals = {(r["src"], r["dst"]): r["bytes"] for r in read(path)["items"]}
    assert totals == {("S1", "S2"): "250000", ("S2", "S1"): "125000"}


def test_netflow_v9_can_replace_same_template_id_without_withdrawal():
    decoder = Decoder()
    first, = decoder.packet(V9)
    # 20-byte header, 4-byte FlowSet header, 4-byte template header.
    changed = bytearray(V9[:28] + V9[32:36] + V9[28:32] + V9[36:])
    struct.pack_into("!I", changed, 12, 101)
    second, = decoder.packet(bytes(changed))
    assert (second.src, second.dst) == (first.dst, first.src)
    assert first.octets == second.octets == 75_000


def test_biflow_directional_totals_retransmission_and_wire_sequence(tmp_path):
    path = tmp_path / "biflow.sqlite"
    template = FORWARD + [(1, 8, 29305), (2, 4, 29305)]
    first = FORWARD_DATA + struct.pack("!QI", 2**64 - 1, 100)
    second = FORWARD_DATA + struct.pack("!QI", 0, 0)
    packet = ipfix(ipfix_sets(template, first + second))
    stats = write(path, packet, packet)
    assert (stats["added"], stats["duplicates"]) == (3, 3)
    result = read(path)
    assert result["items"] == [
        dict(src="S2", dst="S1", bytes=str(2**64 - 1), samples=1),
        dict(src="S1", dst="S2", bytes="250000", samples=2)]
    assert result["archive"]["transports"] == [
        dict(name="TCP", bytes=str(2**64 - 1 + 250000), samples=3)]
    # Replay only record two under its original sequence. One Biflow is
    # still one wire record even when it creates two accounting rows.
    replay = ipfix(ipfix_sets(template, second), sequence=11)
    assert write(path, replay)["duplicates"] == 1
    assert read(path)["items"] == result["items"]


def test_biflow_independent_time_windows_and_rollback(tmp_path):
    path = tmp_path / "reverse.sqlite"
    fields = FORWARD + [(152, 8, 29305), (1, 3, 29305), (153, 8, 29305)]

    def packet(end, sequence):
        data = FORWARD_DATA + struct.pack("!Q", 1791882007500) + (75_000).to_bytes(3, "big") + struct.pack("!Q", end)
        return ipfix(ipfix_sets(fields, data), sequence=sequence)

    assert write(path, packet(1791882012000, 10))["added"] == 2
    cut = "2026-10-13T09:00:07Z"
    assert read(path, end=cut)["items"] == [dict(src="S1", dst="S2", bytes="125000", samples=1)]
    assert read(path, start=cut)["items"] == [dict(src="S2", dst="S1", bytes="75000", samples=1)]
    with pytest.raises(ValueError, match="流时间无效"):
        write(path, V5, packet(1791882007000, 11))
    assert read(path)["counts"]["used"] == 2
    assert read(path)["archive"]["latest"]["added"] == 2


@pytest.mark.parametrize("extra", [
    [(1, 9, 29305)], [(1, 4, 29305)] * 2, [(2, 4, 29305)],
    [(1, 4, 29305), (150, 4, 29305)], [(1, 4, 29305), (8, 4, 29305)],
    [(1, 4, 29305), (34, 4, 29305)], [(85, 4, 29305)],
])
def test_incomplete_or_unsupported_biflow_does_not_bill_just_forward(tmp_path, extra):
    path = tmp_path / "bad"
    raw = FORWARD_DATA + bytes(sum(size for _, size, _ in extra))
    with pytest.raises(ValueError):
        write(path, V5, ipfix(ipfix_sets(FORWARD + extra, raw)))
    assert not path.exists()


def test_unrelated_enterprise_number_is_not_a_reverse_delta(tmp_path):
    path = tmp_path / "vendor"
    packet = ipfix(ipfix_sets(FORWARD + [(1, 4, 32473)], FORWARD_DATA + struct.pack("!I", 50000)))
    assert write(path, packet)["added"] == 1
    assert read(path)["items"] == [dict(src="S1", dst="S2", bytes="125000", samples=1)]


def test_ipfix_boot_and_export_in_same_second():
    fields = [(8, 4), (12, 4), (1, 2), (160, 8), (22, 4), (21, 4)]

    def decode(init):
        data = IPV4_PAIR + struct.pack("!HQII", 1000, init, 10, 20)
        return list(Decoder().packet(ipfix(ipfix_sets(fields, data))))

    flow, = decode(1850000000123)
    assert (flow.start, flow.end) == (1850000000133, 1850000000143)
    with pytest.raises(ValueError):
        decode(1850000001000)
    with pytest.raises(ValueError):
        decode(1850000000990)


def test_biflow_cli_to_http_replay(tmp_path, capsys):
    archive = tmp_path / "bidirectional.sqlite"
    packet = tmp_path / "record.ipfix"
    fields = FORWARD + [(1, 4, 29305), (2, 2, 29305)]
    packet.write_bytes(ipfix(ipfix_sets(fields, FORWARD_DATA + struct.pack("!IH", 75_000, 120))))
    args = ["--archive", str(archive), "--replay", "--boundary", "demo", "--packet", str(packet)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["added"] == 2
    # Inconsistent packet and byte counts must not replace the successful import.
    packet.write_bytes(ipfix(ipfix_sets(fields, FORWARD_DATA + struct.pack("!IH", 0, 120)), sequence=11))
    assert main(args) == 2
    assert "反向包数" in capsys.readouterr().err

    async def run():
        app = create_app(Settings(db_path=tmp_path / "store", flow_replay=archive))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/api/v1/traffic/matrix", params={
                    "from": START, "to": END, "kind": "replay", "source": "sample"})
                assert response.status_code == 200
                return response.json()["data"]

    result = asyncio.run(run())
    assert not result["archive"]["in_memory"]
    assert result["archive"]["latest"]["packets"] == 1
    assert result["items"] == [
        dict(src="S1", dst="S2", bytes="125000", samples=1),
        dict(src="S2", dst="S1", bytes="75000", samples=1)]
    assert "192.0.2." not in json.dumps(result)
