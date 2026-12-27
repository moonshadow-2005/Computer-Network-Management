"""Offline regression tests for the isolated measurements and the course graph."""
from datetime import datetime, timedelta, timezone
import ipaddress
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.core.db import Database, decode, utc_now
from app.core.network_inventory import NODES
from app.modules.alarm_status import AlarmSnapshot
from app.modules.discovery import store_inventory, topology
from app.modules.fault_config import acknowledge_event, diff_snapshots, record_ping, save_snapshot
from tools.verify_snapshots import compare_router
from tools.verify_topology import check_graph, historical_graph


RECORD = Path(__file__).parent / "fixtures" / "isolated_recovery_20261224.json"


class FaultAcceptance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "replay.sqlite3")
        self.db.initialize()
        self.case = json.loads(RECORD.read_text(encoding="utf-8"))
        with self.db.connect() as conn:
            conn.execute("""INSERT INTO devices(device_id,label,address,role,identity_status,data_source)
                         VALUES ('lab-peer','Isolated peer','192.0.2.2','test-host','isolated','live')""")

    def test_replay_measured_losses_and_recovery(self):
        self.assertFalse(self.case["course_dev"])
        samples = self.case["samples"]
        self.assertEqual([s["loss_pct"] for s in samples], [0, 100, 100, 100, 100, 0, 0])
        self.assertEqual([s["confirmed"] for s in samples], [False] * 3 + [True] * 2 + [False] * 2)
        for s in samples:
            self.assertGreater(s["packets_sent"], 0)
            self.assertEqual(s["loss_pct"], 100 * (1 - s["packets_received"] / s["packets_sent"]))
            saved = record_ping(self.db, s["device_id"], s["target"], s["sampled_at"], s)
            self.assertEqual(saved["sample_id"], s["sample_id"])
            now = datetime.fromisoformat(s["sampled_at"].replace("Z", "+00:00"))
            self.assertEqual(bool(AlarmSnapshot(self.db, now).confirmed), s["confirmed"])
            event = self.db.row("SELECT * FROM events")
            self.assertEqual(event and event["state"], s["event_state"])
            self.assertEqual(event and event["acknowledged_at"], s["acknowledged_at"])
            if s["sample_id"] == 4:
                with patch("app.modules.fault_config.utc_now", return_value=self.case["event"]["acknowledged_at"]):
                    self.assertEqual(acknowledge_event(self.db, event["event_id"])["state"], "active")
        only, = self.db.rows("SELECT * FROM events")
        only["evidence_sample_ids"] = decode(only["evidence_sample_ids"])
        # Historical 0.8.3 retained only samples 4–6. Replaying now must
        # preserve both earlier failures without rewriting the archived fixture.
        self.assertEqual(self.case["event"]["evidence_sample_ids"], [4, 5, 6])
        self.assertEqual(only, {**self.case["event"], "evidence_sample_ids": [2, 3, 4, 5, 6]})

    def test_dev_ping_timeout_and_recovery_do_not_raise_a_down_alarm(self):
        case = json.loads(RECORD.with_name("dev_r5_20261224.json").read_text(encoding="utf-8"))
        device = case["device_id"]
        target = self.db.row("SELECT address FROM devices WHERE device_id=?", (device,))["address"]
        self.assertEqual([r["ping"]["query_status"] for r in case["samples"]],
                         ["ok", "timeout", "timeout", "ok", "ok"])
        for row in case["samples"]:
            ping, interface = row["ping"], row["interface"]
            self.assertEqual((interface["query_status"], interface["admin_status"], interface["oper_status"]),
                             ("ok", "up", "up"))
            if ping["query_status"] == "timeout":
                self.assertIsNone(ping["loss_pct"])
                self.assertIsNone(ping["packets_sent"])
            else:
                self.assertEqual((ping["packets_sent"], ping["packets_received"]), (2, 2))
            result = record_ping(self.db, device, target, ping["sampled_at"], dict(ping, error=None))
            self.assertEqual(result["active_event_id"], row["active_event_id"])
            self.assertEqual(result["failure_streak"], 0)
        self.assertEqual(self.db.rows("SELECT * FROM events"), [])

    @staticmethod
    def comparison_input(current):
        at, device = current["sampled_at"], current["device_id"]
        start = datetime.fromisoformat(at.replace("Z", "+00:00")) - timedelta(seconds=1)
        run = dict(state="succeeded", data_source="live",
                   started_at=start.isoformat().replace("+00:00", "Z"), finished_at=at)
        detail = dict(device_id=device, status="ok", interfaces=1, routes=1,
                      network_discovery=dict(discovery_id=42, query_status="ok", address_count=1))
        common = dict(device_id=device, sampled_at=at, data_source="live", query_status="ok", discovery_id=42)
        tables = [[{**v, **common, key: k} for k, v in current["content"][section].items()]
                  for section, key in [("interfaces", "interface_id"), ("routes", "route_id"),
                                       ("addresses", "address_id")]]
        return run, detail, [common], *tables

    def test_full_snapshot_export_detects_change_and_rollback(self):
        before, during, restored = self.case["snapshots"]
        # A post-collection export can include the current snapshot and newer rows.
        for current, expected in [(during, before), (restored, during)]:
            with self.subTest(snapshot=current["snapshot_id"]):
                args = self.comparison_input(current)
                result = compare_router(*args, [restored, before, during])
                self.assertEqual(result["snapshot_id"], expected["snapshot_id"])
                self.assertEqual(result["changes"], 4)
        # A genuinely unchanged collection may reuse the last stored snapshot.
        unchanged = compare_router(*self.comparison_input(restored), [before])
        self.assertEqual(unchanged["changes"], 0)

    def test_snapshot_comparison_needs_a_pre_run_live_baseline(self):
        before, during, restored = self.case["snapshots"]
        args = self.comparison_input(during)
        same_start = dict(before, sampled_at=args[0]["started_at"])
        local = datetime.fromisoformat(during["sampled_at"].replace("Z", "+00:00"))
        same_instant = dict(during, sampled_at=local.astimezone(timezone(timedelta(hours=-5))).isoformat())
        for candidates in ([during], [same_start], [same_instant], [restored],
                           [dict(before, data_source="sample")], [dict(before, device_id="other")]):
            with self.subTest(candidates=candidates), self.assertRaisesRegex(ValueError, "历史实测快照"):
                compare_router(*args, candidates)

    def test_offline_comparison_requires_one_complete_round(self):
        before, during, _ = self.case["snapshots"]
        run, detail, discoveries, *tables = self.comparison_input(during)

        def verify():
            return compare_router(run, detail, discoveries, *tables, [before])

        self.assertEqual(verify()["changes"], 4)
        before["content"]["addresses"] = None
        self.assertEqual(verify()["incomplete_sections"], ["addresses"])
        tables[2][0]["discovery_id"] = 41
        with self.assertRaisesRegex(ValueError, "地址来源"):
            verify()
        tables[0][0]["sampled_at"] = before["sampled_at"]
        with self.assertRaisesRegex(ValueError, "其他时间"):
            verify()
        tables[1].clear()
        with self.assertRaisesRegex(ValueError, "条数"):
            verify()

    def test_measured_snapshot_changes_and_rollback(self):
        for row in self.case["snapshots"]:
            content = row["content"]
            iid = [{"interface_id": key, **v} for key, v in content["interfaces"].items()]
            routes = [{"route_id": key, **v} for key, v in content["routes"].items()]
            sid = save_snapshot(self.db, row["device_id"], row["sampled_at"], iid, routes,
                                addresses=list(content["addresses"].values()))
            self.assertEqual(sid, row["snapshot_id"])
        diffs = [diff_snapshots(self.db, a, b) for a, b in [(1, 2), (2, 3), (1, 3)]]
        self.assertEqual(diffs, self.case["diffs"])
        for diff in diffs[:2]:
            self.assertFalse(diff["incomplete_sections"])
            self.assertCountEqual([(c["kind"], c["change"]) for c in diff["changes"]],
                                  [(k, op) for k in ("routes", "addresses") for op in ("added", "removed")])
        self.assertEqual(diffs[2]["changes"], [])

    def test_snapshot_deduplication_respects_source_and_missing_sections(self):
        def save(source, addresses):
            return save_snapshot(self.db, "lab-peer", utc_now(), [], [], source, addresses)
        sample = save("sample", [])
        measured = save("live", [])
        self.assertNotEqual(sample, measured)
        self.assertEqual(save("sample", []), sample)
        self.assertEqual(diff_snapshots(self.db, sample, measured)["data_source"], "mixed")
        incomplete = save("live", None)
        self.assertEqual(diff_snapshots(self.db, measured, incomplete)["incomplete_sections"], ["addresses"])


class TopologyAcceptance(unittest.TestCase):
    def test_archived_relationships_are_not_live_verification(self):
        graph = historical_graph()
        result = check_graph(graph, historical=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["nodes"], result["addresses"], result["subnets"],
                          result["links"], result["buses"]), (11, 24, 10, 16, 2))
        self.assertEqual(len(check_graph(graph)["insufficient_evidence"]), 11)

    def test_wrong_endpoints_masks_and_duplicate_links_are_detected(self):
        graph = historical_graph()
        edge = graph["edges"][0]
        edge["endpoints"][0]["mask"] = "255.255.255.255"
        edge["physical_link_confirmed"] = True
        edge["target"] = "R8"
        graph["edges"].append(edge)
        result = check_graph(graph, historical=True)
        self.assertFalse(result["ok"])
        for issue in ["掩码", "端点", "重复连接", "缺少连接", "重复地址"]:
            self.assertIn(issue, str(result["issues"]))

    def test_complete_export_and_failed_discovery(self):
        # Synthetic telemetry exercises the export path, never the actual DEV.
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "topology.sqlite3")
            db.initialize()
            now = utc_now()
            for spec in NODES:
                device = spec["device_id"]
                addresses = []
                for row in spec["addresses"]:
                    index = row["if_index"] or 2
                    iid = f"{device}:{index}"
                    network = ipaddress.ip_network(row["address"] + "/" + row["mask"], strict=False)
                    with db.connect() as conn:
                        conn.execute("""INSERT INTO interfaces
                            (interface_id,device_id,if_index,query_status,sampled_at,data_source)
                            VALUES (?,?,?,'ok',?,'live')""", (iid, device, index, now))
                    addresses.append({**row, "if_index": index, "interface_id": iid, "network": str(network)})
                store_inventory(db, device, now, addresses)
            data = topology(db)
            basis = {e["source"]: e["basis"] for e in data["edges"] if e["kind"] == "ip_subnet"}
            self.assertIn("本机", basis["dev"])
            self.assertIn("SNMP", basis["host-2"])
            graph = data["machine_graph"]
            self.assertTrue(check_graph(graph)["ok"])
            graph["edges"][0]["endpoints"][0]["sampled_at"] = "2000-01-01T00:00:00Z"
            self.assertFalse(check_graph(graph)["ok"])
            store_inventory(db, "host-2", now, [], status="unavailable")
            failed = check_graph(topology(db)["machine_graph"])
            self.assertEqual(failed["insufficient_evidence"], ["R6"])
            self.assertFalse(failed["ok"])


if __name__ == "__main__":
    unittest.main()
