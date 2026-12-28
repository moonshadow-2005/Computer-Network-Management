from __future__ import annotations

import ipaddress
import json
import logging
import threading
import time
from datetime import datetime
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from app.collectors import local, ping
from app.collectors.snmp import InventoryMeter, SnmpClient, SnmpError
from app.core.config import Settings
from app.core.db import Database, utc_now
from app.modules.alarm_status import AlarmSnapshot, course_network, fresh
from app.modules.fault_config import record_interface_status, record_ping, save_snapshot
from app.modules.perf_accounting import record_counter
from app.modules.security import record_snmp_access_risk, record_utilization_risk
from app.modules.discovery import read_inventory, store_inventory
from app.modules import independent_alerts
from app.modules.reliability import Pulse
from app.core.network_inventory import NODES, router_capable


_ENDPOINTS = {(n["device_id"], n["address"]): n["node_id"] for n in NODES}


IF_INDEX = "1.3.6.1.2.1.2.2.1.1"
IF_DESCR = "1.3.6.1.2.1.2.2.1.2"
IF_ADMIN = "1.3.6.1.2.1.2.2.1.7"
IF_OPER = "1.3.6.1.2.1.2.2.1.8"
IF_SPEED = "1.3.6.1.2.1.2.2.1.5"
IF_HIGH_SPEED = "1.3.6.1.2.1.31.1.1.1.15"
IF_IN = "1.3.6.1.2.1.31.1.1.1.6"
IF_OUT = "1.3.6.1.2.1.31.1.1.1.10"
IF_DISCONTINUITY = "1.3.6.1.2.1.31.1.1.1.19"
ROUTE_DEST = "1.3.6.1.2.1.4.21.1.1"
ROUTE_IF_INDEX = "1.3.6.1.2.1.4.21.1.2"
ROUTE_NEXT_HOP = "1.3.6.1.2.1.4.21.1.7"
ROUTE_MASK = "1.3.6.1.2.1.4.21.1.11"
SYS_UPTIME = "1.3.6.1.2.1.1.3.0"


@dataclass
class CollectorService:
    database: Database
    settings: Settings

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._pending_finish: tuple[tuple, list] | None = None
        self._stop = threading.Event()
        self._poll_stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._scheduled_success: tuple[threading.Thread, int] | None = None
        self._rate_thread: threading.Thread | None = None
        self._rate_period = max(25.0, self.settings.poll_interval_s)
        # Only accessed inside a database write transaction.
        self._last_fast: dict[str, float] = {}
        self.pulse = Pulse(self.database, self.settings, self._stop)

    def start(self) -> None:
        if self.settings.enable_live and self.settings.poll_interval_s > 0:
            self.pulse.start()
            self._thread = threading.Thread(target=self._loop, name="nms-collector", daemon=True)
            self._thread.start()
            if self.settings.snmp_community and self._rate_period < 60:
                self._rate_thread = threading.Thread(target=self._rate_loop, name="nms-interface-rates", daemon=True)
                self._rate_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._poll_stop.set()
        self.pulse.join()
        if self._rate_thread:
            self._rate_thread.join(timeout=10)
        if self._thread:
            self._thread.join(timeout=30)

    def _rate_loop(self):
        # A single background reader. No overlapping runs or catch-up bursts.
        delay = self._rate_period
        while not self._stop.wait(delay):
            start = time.monotonic()
            try:
                self._sample_rates()
            except Exception as exc:
                logging.getLogger(__name__).warning("Interface rate cycle failed (%s)", type(exc).__name__)
            delay = max(3.0, self._rate_period - (time.monotonic() - start))

    def _sample_rates(self):
        """Read counters only on already observed course interfaces, never discover new targets."""
        if not (self.settings.enable_live and self.settings.snmp_community and self.settings.poll_interval_s > 0):
            return
        snapshot = AlarmSnapshot(self.database)
        if not self._stop.is_set() and snapshot.inventory_ok("dev"):
            self._sample_local(snapshot)
        client = SnmpClient(self.settings.snmp_community, min(self.settings.snmp_timeout_s, 1.5))
        for node in snapshot.nodes:
            if self._stop.is_set():
                return
            device_id = node["device_id"]
            device = snapshot.devices[device_id]
            if (device["data_source"] != "live" or not router_capable(device)
                    or not snapshot.inventory_ok(device_id)):
                continue
            ports = {}
            for row in snapshot.addresses.get(device_id, []):
                iface = snapshot.interfaces.get(row["interface_id"])
                if (not fresh(row, snapshot.now) or not fresh(iface, snapshot.now)
                        or iface["device_id"] != device_id or iface["if_index"] != row["if_index"]
                        or iface["query_status"] != "ok" or iface["oper_status"] != "up"
                        or iface["admin_status"] != "up" or not course_network(ipaddress.ip_network(row["network"]))):
                    continue
                ports[iface["if_index"]] = iface
            if not ports:
                continue
            # Course routers have 2–3 visible ports. Cap each PDU at 16 bindings.
            for start in range(0, len(ports), 5):
                if self._stop.is_set():
                    return
                indices = list(ports)[start:start+5]
                keys = [SYS_UPTIME] + [f"{oid}.{idx}" for idx in indices
                                       for oid in (IF_IN, IF_OUT, IF_DISCONTINUITY)]
                try:
                    values = client.get_many(device["address"], keys)
                except SnmpError:
                    # No invented measurement. The regular collector retains single-GET fallback.
                    break
                if any(type(v.value) is not int or not 0 <= v.value < 2**64 for v in values):
                    continue
                at = utc_now()
                with self.database.transaction():
                    for n, idx in enumerate(indices):
                        incoming, outgoing, change = (v.value for v in values[1+3*n:4+3*n])
                        self._save_counter(ports[idx], at, values[0].value, incoming, outgoing, change, fast=True)

    def _sample_local(self, snapshot: AlarmSnapshot):
        """Revalidate DEV on every read. A missing local reader must not stop SNMP."""
        device = snapshot.devices.get("dev", {})
        try:
            rows = local.interfaces(device)
        except (OSError, ValueError, subprocess.SubprocessError):
            return
        if len(rows) != 1:
            return
        row = rows[0]
        iface = snapshot.interfaces.get(f"dev:{row['ifindex']}")
        if (not fresh(iface, snapshot.now) or iface["device_id"] != "dev"
                or iface["if_index"] != row["ifindex"] or iface["description"] != row["ifname"]
                or iface["query_status"] != "ok" or iface["oper_status"] != "up"
                or iface["admin_status"] != "up" or not any(
                    a["interface_id"] == iface["interface_id"] and a["address"] == device["address"]
                    and fresh(a, snapshot.now) for a in snapshot.addresses.get("dev", []))):
            return
        values = local.counters(row)
        at = utc_now() if values else None
        if values:
            with self.database.transaction():
                self._save_counter(iface, at, *values, None, fast=True)

    def _save_counter(self, iface, at, uptime, incoming, outgoing, change, *, fast=False):
        """Both writers use the same serialized transaction and monotonic sample order."""
        iid, device_id = iface["interface_id"], iface["device_id"]
        if self._rate_thread or fast:
            if not fast and time.monotonic() - self._last_fast.get(iid, float("-inf")) < self._rate_period + 5:
                return
            previous = self.database.row("SELECT sampled_at FROM counter_samples WHERE interface_id=? "
                                         "ORDER BY sampled_at DESC,sample_id DESC LIMIT 1", (iid,))
            if previous:
                gap = datetime.fromisoformat(at.replace("Z","+00:00")) - datetime.fromisoformat(
                    previous["sampled_at"].replace("Z","+00:00"))
                if gap.total_seconds() < 8:
                    return
        metric = record_counter(
            self.database, iid, incoming if isinstance(incoming, int) else None,
            outgoing if isinstance(outgoing, int) else None, at,
            uptime if isinstance(uptime, int) else None, change if isinstance(change, int) else None,
            query_status="ok" if isinstance(incoming, int) and isinstance(outgoing, int) else "error",
            reference_speed_bps=iface["reference_speed_bps"],
        )
        record_utilization_risk(self.database, device_id, iid, metric["metric_id"])
        if fast:
            self._last_fast[iid] = time.monotonic()

    def _loop(self) -> None:
        poll_stop = self._poll_stop
        while not self._stop.is_set() and not poll_stop.wait(self.settings.poll_interval_s):
            if self._stop.is_set():
                return
            try:
                result = self.run_once()
                if result:
                    self.pulse.inventory_finished(result["run_id"], result["state"])
                if result and result.get("state") == "succeeded":
                    # Manual, single-device requests cannot prove the poll loop recovered.
                    self._scheduled_success = (threading.current_thread(), result["run_id"])
            except Exception as exc:
                # A failed run-record write may leave no evidence in the DB.
                logging.getLogger(__name__).warning("Collection cycle failed (%s)", type(exc).__name__)
                continue

    def run_once(self, device_id: str | None = None) -> dict:
        if not self.settings.enable_live:
            raise RuntimeError("live collection is disabled; set NMS_ENABLE_LIVE=1 on DEV")
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("a collection cycle is already running")
        try:
            return self._run_locked(device_id)
        finally:
            # Both the initial INSERT and the final UPDATE can time out on a busy DB.
            self._lock.release()

    def _finish_pending_run(self) -> None:
        if self._pending_finish is not None:
            status, traffic = self._pending_finish
            with self.database.connect() as db:
                updated = db.execute(
                    "UPDATE collector_runs SET finished_at=?,state=?,details=? WHERE run_id=? AND state='running'",
                    status,
                )
                if updated.rowcount and traffic:
                    db.executemany("""INSERT INTO inventory_traffic
                        (run_id,node,started_at,finished_at,requests,replies,sent,received)
                        VALUES (?,?,?,?,?,?,?,?)""", traffic)
            self._pending_finish = None

    def _run_locked(self, device_id: str | None) -> dict:
        # Retry a failed status write without replaying device operations.
        self._finish_pending_run()
        started = utc_now()
        details: list[dict] = []
        traffic = []
        with self.database.connect() as db:
            run_id = db.execute(
                "INSERT INTO collector_runs(started_at,state,details) VALUES (?,'running','[]')",
                (started,),
            ).lastrowid
        try:
            rows = self.database.rows(
                "SELECT * FROM devices WHERE role IN ('router-candidate','test-host','dev') AND (? IS NULL OR device_id=?) ORDER BY device_id",
                (device_id, device_id),
            )
            if not rows:
                raise ValueError("no matching managed device")
            if device_id is None:
                for row in rows:
                    if row["data_source"] != "sample":
                        row["_inventory_node"] = _ENDPOINTS.get((row["device_id"], row["address"]))
            # Scheduled inventory only consumes the latest committed pulse. Manual
            # collection retains its own explicit measurement and result.
            if self.pulse.enabled and threading.current_thread() is self._thread:
                for row in rows:
                    row["_pulse"] = self.pulse.latest(row)
            # Separate clients and short DB transactions; one slow target does not
            # serialize all ten routers or stop reachability observations.
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="nms-target") as pool:
                details.extend(pool.map(self._collect_device, rows))
            # Only a full inventory can prove this collector is on the registered
            # DEV. Do not infer that from a demo, a single-device run or an alias.
            local = any(d.pop("_dev_observed", False) for d in details if d.get("device_id") == "dev")
            for detail in details:
                sample = detail.pop("_traffic", None)
                if sample and local:
                    traffic.append((run_id, *sample))
            independent_alerts.check_address_conflicts(self.database)
            state = "succeeded" if all(x["status"] == "ok" for x in details) else "partial"
            return {"run_id": run_id, "started_at": started, "state": state, "details": details}
        except BaseException as exc:
            state = "failed"
            details.append({"status": "error", "reason": str(exc)[:180]})
            raise
        finally:
            self._pending_finish = ((utc_now(), state, json.dumps(details, ensure_ascii=False), run_id), traffic)
            self._finish_pending_run()

    def _collect_device(self, device: dict) -> dict:
        result = {"device_id": device["device_id"]}
        node = device.get("_inventory_node")
        try:
            reachability = device.get("_pulse") or self._host(device)
            result["ping"] = reachability
            if router_capable(device):
                if not self.settings.snmp_community:
                    return {**result, "status": "unavailable", "reason": "NMS_SNMP_COMMUNITY is not configured"}
                client = SnmpClient(self.settings.snmp_community, self.settings.snmp_timeout_s)
                if node and node != "DEV":
                    client.meter = meter = InventoryMeter()
                    begin = utc_now()
                    try:
                        outcome = self._router(client, device)
                    finally:
                        finish = utc_now()
                        if meter.requests and begin <= finish:
                            result["_traffic"] = (node, begin, finish, meter.requests, meter.replies,
                                                  meter.sent, meter.received)
                else:
                    outcome = self._router(client, device)
                if outcome["status"] == "ok" and reachability["status"] != "ok":
                    outcome["status"] = "partial"
                return {**result, **outcome}
            if device["role"] == "dev":
                observed = self._local_interfaces(device)
                if node == "DEV":
                    result["_dev_observed"] = observed
            return {**result, **reachability}
        except (SnmpError, OSError, ValueError, subprocess.SubprocessError) as exc:
            # Persist a failed inventory attempt so stale successes cannot look current.
            if router_capable(device):
                failed_at = utc_now()
                store_inventory(self.database, device["device_id"], failed_at, [], "unavailable", issues=[str(exc)[:180]])
                with self.database.connect() as db:
                    independent_alerts.check_routes(db, device["device_id"], failed_at, None)
            return {**result, "status": "error", "reason": str(exc)[:180]}

    def _local_interfaces(self, device: dict) -> bool:
        # The DEV interface is inspected locally, without requiring SNMP or root.
        rows = local.interfaces(device) if self.settings.enable_live else []
        addresses = []
        sampled_at = utc_now()
        for iface in rows:
            relevant = [a for a in iface.get("addr_info", []) if a.get("family") == "inet" and
                        a.get("local") == device["address"]]
            if not relevant:
                continue
            index = iface["ifindex"]
            iid = f"{device['device_id']}:{index}"
            admin = "up" if "UP" in iface.get("flags", []) else "down"
            # A stacked interface can be administratively up but lose its
            # underlying link. Keep UNKNOWN / DORMANT out of the down streak.
            oper = {"UP": "up", "DOWN": "down", "LOWERLAYERDOWN": "down"}.get(iface.get("operstate"))
            with self.database.connect() as db:
                db.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,description,
                    admin_status,oper_status,query_status,sampled_at,data_source) VALUES (?,?,?,?,?,?,?,?, 'live')
                    ON CONFLICT(interface_id) DO UPDATE SET description=excluded.description,
                    admin_status=excluded.admin_status,oper_status=excluded.oper_status,
                    reference_speed_bps=NULL, query_status=excluded.query_status,sampled_at=excluded.sampled_at,data_source='live'""",
                    (iid,device["device_id"],index,iface["ifname"],admin,oper,"ok" if oper else "unknown",sampled_at))
            record_interface_status(self.database,iid,device["device_id"],sampled_at,admin,oper,
                                    "ok" if oper else "unknown",self.settings.fault_threshold)
            values = local.counters(iface) if len(rows) == 1 else None
            if values:
                port = {"interface_id": iid, "device_id": device["device_id"], "reference_speed_bps": None}
                with self.database.transaction():
                    self._save_counter(port, sampled_at, *values, None)
            for addr in relevant:
                net = ipaddress.ip_network(f"{addr['local']}/{addr['prefixlen']}",strict=False)
                addresses.append({"interface_id":iid,"if_index":index,"address":addr["local"],
                                  "mask":str(net.netmask),"network":str(net)})
        store_inventory(self.database,device["device_id"],sampled_at,addresses,
                        "ok" if addresses else "unavailable",sys_name="DEV",
                        issues=[] if addresses else ["DEV management address not present on local interfaces"])
        return bool(addresses)

    def _host(self, device: dict) -> dict:
        result = ping.probe(device["address"], self.settings.ping_timeout_s)
        saved = record_ping(self.database, device["device_id"], device["address"],
                            utc_now(), result, self.settings.fault_threshold)
        independent_alerts.check_latency(self.database, device["device_id"], saved["sample_id"])
        return {"status": result["query_status"], "ping_sample_id": saved["sample_id"],
                "active_event_id": saved["active_event_id"], "loss_pct": result["loss_pct"]}

    def _router(self, snmp: SnmpClient, device: dict) -> dict:
        device_id, address = device["device_id"], device["address"]
        sampled_at = utc_now()
        try:
            uptime = snmp.get(address, SYS_UPTIME).value
        except (SnmpError, OSError) as exc:
            # An invalid response or a later table-walk failure isn't an outage.
            timeout = isinstance(exc, TimeoutError) or isinstance(exc.__cause__, TimeoutError) or str(exc) == "SNMP query timed out"
            independent_alerts.check_snmp(self.database, device_id, sampled_at, "timeout" if timeout else "unknown")
            raise
        independent_alerts.check_snmp(self.database, device_id, sampled_at, "ok", uptime)
        record_snmp_access_risk(self.database, device_id, sampled_at,
                                self.settings.snmp_community in {"public", "private"})
        index_values = snmp.walk(address, IF_INDEX, self.settings.max_interfaces)
        if not index_values:
            raise SnmpError("interface index table is empty")
        interfaces: list[dict] = []
        problems: list[str] = []
        grouped = callable(getattr(snmp, "get_many", None))
        for item in index_values:
            if_index = item.value
            if not isinstance(if_index, int) or if_index <= 0:
                problems.append("invalid interface index")
                continue
            oids = {"description": IF_DESCR, "admin_status": IF_ADMIN, "oper_status": IF_OPER,
                    "high_speed": IF_HIGH_SPEED, "in_octets": IF_IN, "out_octets": IF_OUT,
                    "discontinuity": IF_DISCONTINUITY}
            counter_at = utc_now() if self._rate_thread else sampled_at
            fields = {}
            if grouped:
                try:
                    values = snmp.get_many(address, [f"{oid}.{if_index}" for oid in oids.values()])
                    fields = dict(zip(oids, (v.value for v in values)))
                except SnmpError:
                    grouped = False
            if not grouped:
                for name, oid in oids.items():
                    try:
                        fields[name] = snmp.get(address, f"{oid}.{if_index}").value
                    except SnmpError:
                        fields[name] = None
                        if name in {"admin_status", "oper_status", "in_octets", "out_octets"}:
                            problems.append(f"interface {if_index}: {name} unavailable")
            speed = (fields["high_speed"] * 1_000_000
                     if type(fields["high_speed"]) is int and 0 < fields["high_speed"] < 2**32 else None)
            if speed is None:
                try:
                    raw_speed = snmp.get(address, f"{IF_SPEED}.{if_index}").value
                    # ifSpeed's maximum is a sentinel when the actual value does not fit.
                    speed = raw_speed if type(raw_speed) is int and 0 < raw_speed < 2**32 - 1 else None
                except SnmpError:
                    pass
            interface_id = f"{device_id}:{if_index}"
            interface = {
                "interface_id": interface_id, "device_id": device_id, "if_index": if_index,
                "description": fields["description"],
                "admin_status": _status(fields["admin_status"]),
                # IF-MIB lowerLayerDown(7) applies only to ifOperStatus.
                "oper_status": "down" if fields["oper_status"] == 7 else _status(fields["oper_status"]),
                "reference_speed_bps": speed,
                "query_status": "ok" if fields["admin_status"] is not None and fields["oper_status"] is not None else "error",
                "sampled_at": sampled_at, "data_source": "live",
            }
            with self.database.transaction():
                with self.database.connect() as db:
                    db.execute(
                        """INSERT INTO interfaces
                           (interface_id,device_id,if_index,description,admin_status,oper_status,
                            reference_speed_bps,query_status,sampled_at,data_source)
                           VALUES (:interface_id,:device_id,:if_index,:description,:admin_status,:oper_status,
                            :reference_speed_bps,:query_status,:sampled_at,:data_source)
                           ON CONFLICT(interface_id) DO UPDATE SET
                           description=excluded.description,admin_status=excluded.admin_status,
                           oper_status=excluded.oper_status,reference_speed_bps=excluded.reference_speed_bps,
                           query_status=excluded.query_status,sampled_at=excluded.sampled_at,
                           data_source=excluded.data_source""", interface,
                    )
                interfaces.append(interface)
                record_interface_status(
                    self.database, interface_id, device_id, sampled_at,
                    interface["admin_status"], interface["oper_status"],
                    interface["query_status"], self.settings.fault_threshold,
                )
                self._save_counter(interface, counter_at, uptime, fields["in_octets"], fields["out_octets"],
                                   fields["discontinuity"])
        routes: list[dict] = []
        route_complete = True
        try:
            for item in snmp.walk(address, ROUTE_DEST, self.settings.max_routes):
                suffix = ".".join(str(x) for x in item.oid[len(tuple(int(x) for x in ROUTE_DEST.split("."))):])
                if not isinstance(item.value, str):
                    problems.append("route table contains invalid destination or index")
                    route_complete = False
                    continue
                try:
                    destination = str(ipaddress.IPv4Address(item.value))
                    indexed_destination = str(ipaddress.IPv4Address(suffix))
                except ipaddress.AddressValueError:
                    problems.append("route table contains invalid destination or index")
                    route_complete = False
                    continue
                if destination != indexed_destination:
                    problems.append("route table destination does not match its index")
                    route_complete = False
                    continue
                try:
                    keys = [f"{oid}.{suffix}" for oid in (ROUTE_MASK, ROUTE_NEXT_HOP, ROUTE_IF_INDEX)]
                    if grouped:
                        try:
                            mask, next_hop, if_index = (v.value for v in snmp.get_many(address, keys))
                        except SnmpError:
                            grouped = False
                    if not grouped:
                        mask, next_hop, if_index = [snmp.get(address, key).value for key in keys]
                except SnmpError:
                    problems.append(f"route {suffix}: fields unavailable")
                    route_complete = False
                    continue
                routes.append({"route_id": f"{device_id}:{destination}", "device_id": device_id,
                               "destination": destination, "mask": mask, "next_hop": next_hop,
                               "interface_id": f"{device_id}:{if_index}" if if_index else None,
                               "sampled_at": sampled_at, "data_source": "live"})
        except SnmpError:
            problems.append("route table unavailable")
            route_complete = False
        if route_complete and not routes:
            problems.append("route table returned no entries")
            route_complete = False
        if len(routes) >= self.settings.max_routes:
            problems.append("route walk reached configured limit")
            route_complete = False
        with self.database.connect() as db:
            db.execute("UPDATE devices SET data_source='live',note=? WHERE device_id=?",
                       ("地址有实时 SNMP 响应；节点归属见设备身份清单，非物理机数量", device_id))
            independent_alerts.check_routes(db, device_id, sampled_at, routes if route_complete else None)
            if route_complete:
                for route in routes:
                    db.execute(
                        """INSERT INTO routes(route_id,device_id,destination,mask,next_hop,
                           interface_id,sampled_at,data_source)
                           VALUES (:route_id,:device_id,:destination,:mask,:next_hop,
                           :interface_id,:sampled_at,:data_source)
                           ON CONFLICT(route_id) DO UPDATE SET mask=excluded.mask,
                           next_hop=excluded.next_hop,interface_id=excluded.interface_id,
                           sampled_at=excluded.sampled_at,data_source=excluded.data_source""", route,
                    )
                keep = {route["route_id"] for route in routes}
                for old in db.execute("SELECT route_id FROM routes WHERE device_id=?", (device_id,)).fetchall():
                    if old["route_id"] not in keep:
                        db.execute("DELETE FROM routes WHERE route_id=?", (old["route_id"],))
        if len(index_values) >= self.settings.max_interfaces:
            problems.append("interface walk reached configured limit")
        discovery = read_inventory(snmp, self.database, device_id, address, sampled_at,
                                   {x["interface_id"] for x in interfaces}, self.settings.max_addresses)
        if not problems:
            save_snapshot(self.database, device_id, sampled_at, interfaces, routes,
                          addresses=discovery["addresses"] if discovery["query_status"] == "ok" else None)
        return {"status": "partial" if problems else "ok", "interfaces": len(interfaces),
                "routes": len(routes), "problems": problems,
                "network_discovery": {k: v for k, v in discovery.items() if k != "addresses"}}


def _status(value: object) -> str | None:
    return {1: "up", 2: "down", 3: "testing"}.get(value) if isinstance(value, int) else None
