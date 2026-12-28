from __future__ import annotations

import math
import socket

from app.core.db import Database, decode, encode, utc_now
from app.modules.risk_audit import record_risk_event
from app.modules.scan_detection import ScanPolicy

# Probes only use TCP connect. The protocol column exists so baselines and
# checks can be extended without another schema change, but accepting a value
# that is never actually probed would overstate what the record proves.
SERVICE_PROTOCOLS = ("tcp",)


class BaselineChanged(LookupError):
    """The baseline disappeared or changed while the network check ran."""


def scan_policy_snapshot(sensors: list[dict]) -> dict:
    """The sensor has a separate environment from the dashboard process."""
    defaults = {
        "fast_window_seconds": 60, "fast_port_threshold": ScanPolicy.fast_ports,
        "slow_window_seconds": 900, "slow_port_threshold": ScanPolicy.slow_ports,
        "slow_active_minutes": ScanPolicy.slow_minutes, "quiet_seconds": ScanPolicy.quiet_seconds,
    }
    # Prefer a running sensor, then the most recent available live report.
    candidates = [s for s in sensors if s["data_source"] == "live"
                  and isinstance(s["config"], dict)
                  and all(type(s["config"].get(k)) is int and s["config"][k] > 0 for k in defaults)]
    sensor = max(candidates, key=lambda s: (s["effective_state"] == "running", s["updated_at"]),
                 default=None)
    if sensor is None:
        return {**defaults, "source": "defaults", "sensor_id": None, "updated_at": None,
                "source_note": "暂无真实传感器配置，显示默认阈值。",
                "coverage": "仅配置的本机目标 IP 入站 TCP SYN，不代表整个实验网络。",
                "limitations": "不覆盖 UDP、无 SYN、分布式或低于阈值的探测。"}
    active = sensor["effective_state"] == "running"
    sensor_id = sensor["sensor_id"]
    return {**sensor["config"], "source": "sensor" if active else "last_report",
            "sensor_id": sensor_id, "updated_at": sensor["updated_at"],
            "source_note": (f"采用传感器 {sensor_id} 上报的阈值。" if active else
                            f"显示传感器 {sensor_id} 上次上报的阈值，当前监听状态需核对。")}


def _policy_risk(db, device_id: str, rule: str, observed_at: str, present: bool,
                 evidence: dict, data_source: str, *, actor: str = "system",
                 note: str = "") -> int | None:
    previous = db.execute(
        """SELECT risk_id,state FROM risks WHERE device_id=? AND rule_id=?
           AND data_source=? AND state IN ('open','acknowledged')""",
        (device_id, rule, data_source),
    ).fetchone()
    if present:
        if previous:
            db.execute("UPDATE risks SET last_seen=?,evidence=? WHERE risk_id=?",
                       (observed_at, encode(evidence), previous["risk_id"]))
            return previous["risk_id"]
        risk_id = db.execute("""INSERT INTO risks(device_id,rule_id,level,state,first_seen,last_seen,evidence,data_source)
                            VALUES (?,?,'warning','open',?,?,?,?)""",
                          (device_id, rule, observed_at, observed_at, encode(evidence), data_source)).lastrowid
        record_risk_event(db, risk_id, "created", None, "open", actor, observed_at,
                          note or f"规则 {rule} 首次命中")
        return risk_id
    if previous:
        db.execute("UPDATE risks SET state='resolved',last_seen=?,resolved_at=?,evidence=? WHERE risk_id=?",
                   (observed_at, observed_at, encode(evidence), previous["risk_id"]))
        record_risk_event(db, previous["risk_id"], "resolved", previous["state"], "resolved",
                          actor, observed_at, note or f"规则 {rule} 不再命中")
        return previous["risk_id"]
    return None


def record_snmp_access_risk(database: Database, device_id: str, sampled_at: str,
                            common_default: bool) -> int | None:
    """A different working credential does not prove the old default was revoked."""
    evidence = {"basis":"已成功执行 SNMPv2c 只读查询", "common_default_credential":common_default,
                "observed_from":"DEV 管理端", "other_network_exposure_tested":False,
                "summary":"常见默认 SNMP 团体字可读取管理信息" if common_default else "本次成功查询未命中默认凭据规则",
                "recommendation":"核实管理访问 ACL 与凭据策略；课程环境内的正式配置由维护方确认",
                "vulnerability_confirmed":False, "attack_source_identified":False}
    with database.connect() as db:
        if not common_default:
            previous = db.execute("""SELECT risk_id FROM risks WHERE device_id=? AND
                rule_id='snmp_common_default_read_access' AND data_source='live'
                AND state IN ('open','acknowledged')""",
                (device_id,)).fetchone()
            return previous["risk_id"] if previous else None
        return _policy_risk(db, device_id, "snmp_common_default_read_access", sampled_at,
                            True, evidence, "live")


def check_tcp(address: str, port: int, timeout_s: float = 1.0) -> tuple[str, str | None]:
    try:
        with socket.create_connection((address, port), timeout=timeout_s):
            return "open", None
    except ConnectionRefusedError:
        return "closed", None
    except (TimeoutError, OSError):
        return "unavailable", "TCP connect did not confirm port state"


def _change_type(previous: str | None, state: str) -> str:
    if previous is None:
        return "first_observed"
    return {"open": "opened", "closed": "closed", "unavailable": "unavailable"}[state]


def _record_service_change(db, device_id: str, port: int, protocol: str,
                           previous: str | None, state: str, observed_at: str,
                           data_source: str) -> int | None:
    """Only transitions are recorded; repeated identical checks stay in service_checks."""
    if previous == state:
        return None
    return db.execute(
        """INSERT INTO service_changes(device_id,port,protocol,change_type,from_state,to_state,
           observed_at,data_source) VALUES (?,?,?,?,?,?,?,?)""",
        (device_id, port, protocol, _change_type(previous, state), previous, state,
         observed_at, data_source),
    ).lastrowid


def record_service_check(database: Database, device_id: str, port: int,
                         state: str, error: str | None = None,
                         data_source: str = "live", observed_at: str | None = None,
                         protocol: str = "tcp", actor: str = "system",
                         expected_baseline: dict | None = None) -> dict:
    if state not in {"open", "closed", "unavailable"}:
        raise ValueError("invalid service state")
    if protocol not in SERVICE_PROTOCOLS:
        raise ValueError("only tcp service probing is supported")
    observed_at = observed_at or utc_now()
    with database.connect() as db:
        # Acquire the write transaction after the network operation. The
        # comparison and history writes must see one stable baseline.
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        baseline = db.execute(
            "SELECT * FROM service_baselines WHERE device_id=? AND port=? AND protocol=?",
            (device_id, port, protocol),
        ).fetchone()
        if baseline is None or (expected_baseline is not None and dict(baseline) != expected_baseline):
            raise BaselineChanged("service baseline missing or changed")
        previous = db.execute(
            """SELECT state FROM service_checks WHERE device_id=? AND port=? AND protocol=? AND data_source=?
               ORDER BY check_id DESC LIMIT 1""",
            (device_id, port, protocol, data_source),
        ).fetchone()
        check_id = db.execute(
            """INSERT INTO service_checks(device_id,port,protocol,observed_at,state,error,data_source)
               VALUES (?,?,?,?,?,?,?)""",
            (device_id, port, protocol, observed_at, state, error, data_source),
        ).lastrowid
        change_id = _record_service_change(db, device_id, port, protocol,
                                           previous["state"] if previous else None,
                                           state, observed_at, data_source)
        rule = f"unexpected_open_tcp_{port}"
        open_risk = db.execute(
            """SELECT risk_id,state FROM risks WHERE device_id=? AND rule_id=?
               AND data_source=? AND state IN ('open','acknowledged')""",
            (device_id, rule, data_source),
        ).fetchone()
        evidence = {"check_id": check_id, "port": port, "protocol": protocol,
                    "observed_state": state, "basis": "configured service baseline"}
        risk_id = open_risk["risk_id"] if open_risk else None
        if not baseline["allowed"] and state == "open":
            if open_risk:
                db.execute("UPDATE risks SET last_seen=?,evidence=? WHERE risk_id=?",
                           (observed_at, encode(evidence), risk_id))
            else:
                risk_id = db.execute(
                    """INSERT INTO risks(device_id,rule_id,level,state,first_seen,last_seen,
                       resolved_at,evidence,data_source) VALUES (?,?,'warning','open',?,?,NULL,?,?)""",
                    (device_id, rule, observed_at, observed_at, encode(evidence), data_source),
                ).lastrowid
                record_risk_event(
                    db, risk_id, "created", None, "open", actor, observed_at,
                    f"端口 {port}/{protocol} 在基线中标记为不应开放，检查结果为 open；"
                    "只表示已观测到开放，尚未确认服务用途或漏洞",
                )
        elif open_risk and (state == "closed" or baseline["allowed"]):
            db.execute("UPDATE risks SET state='resolved',last_seen=?,resolved_at=?,evidence=? WHERE risk_id=?",
                       (observed_at, observed_at, encode(evidence), risk_id))
            record_risk_event(
                db, risk_id, "resolved", open_risk["state"], "resolved", actor, observed_at,
                f"端口 {port}/{protocol} 检查结果为 {state}，基线 allowed={int(baseline['allowed'])}；"
                "风险状态解除不代表漏洞已修复",
            )
        from app.modules.independent_alerts import check_service
        critical_id = check_service(db, baseline, check_id, observed_at, state, data_source, actor)
        if port == 23 and state in {"open", "closed"}:
            _policy_risk(db, device_id, "possible_telnet_service_tcp_23", observed_at, state == "open",
                         {**evidence, "summary": ("TCP/23 开放，需核实是否提供明文 Telnet 管理服务"
                                                  if state == "open" else "复查时 TCP/23 已关闭。"),
                          "basis":"端口号和连接结果的启发式线索，未识别实际协议或验证漏洞",
                          "vulnerability_confirmed":False}, data_source, actor=actor)
        return {"check_id": check_id, "state": state, "risk_id": critical_id or risk_id,
                "protocol": protocol, "change_id": change_id,
                "change_type": _change_type(previous["state"] if previous else None, state)
                if previous is None or previous["state"] != state else None}


def record_utilization_risk(database: Database, device_id: str, interface_id: str,
                            metric_id: int, threshold_pct: float = 80.0,
                            consecutive: int = 3) -> int | None:
    """Flag sustained high utilization on a single recorded reference basis."""
    if not 0 < threshold_pct <= 100 or consecutive < 2:
        raise ValueError("invalid utilization rule configuration")

    def usable(row):
        return (row["valid"] == 1 and not row["invalid_reason"] and row["data_source"] == "live"
                and row["speed_bps"] is not None and all(
                    isinstance(x, (int, float)) and math.isfinite(x) and x >= 0
                    for x in (row["in_util_pct"], row["out_util_pct"])))

    rule = f"high_utilization_{interface_id}"
    with database.connect() as db:
        current = db.execute("""SELECT m.*,r.speed_bps,r.source AS reference_source
            FROM metric_samples m LEFT JOIN metric_references r USING(metric_id)
            WHERE m.metric_id=? AND m.interface_id=?""", (metric_id, interface_id)).fetchone()
        if current is None:
            raise LookupError("metric not found")
        opened = db.execute(
            """SELECT risk_id,state,evidence FROM risks WHERE device_id=? AND rule_id=?
               AND data_source='live' AND state IN ('open','acknowledged')""",
            (device_id, rule),
        ).fetchone()
        if not usable(current):
            return opened["risk_id"] if opened else None
        high = max(current["in_util_pct"], current["out_util_pct"]) >= threshold_pct
        evidence = {"metric_id": metric_id, "interface_id": interface_id,
                    "threshold_pct": threshold_pct, "in_util_pct": current["in_util_pct"],
                    "out_util_pct": current["out_util_pct"],
                    "reference_speed_bps": current["speed_bps"], "reference_source": current["reference_source"],
                    "basis": "interface utilization, not attribution of attack source"}
        prior = decode(opened["evidence"], {}) if opened else {}
        if isinstance(prior.get("metric_id"), int) and metric_id <= prior["metric_id"]:
            return opened["risk_id"]
        changed = opened and (prior.get("reference_speed_bps"), prior.get("reference_source")) != (
            current["speed_bps"], current["reference_source"])
        if not high and not opened:
            return None
        recent = db.execute(
            """SELECT m.*,r.speed_bps,r.source AS reference_source
               FROM metric_samples m LEFT JOIN metric_references r USING(metric_id)
               WHERE m.interface_id=? AND m.sampled_at<=? AND m.metric_id<=?
               ORDER BY m.sampled_at DESC,m.metric_id DESC LIMIT ?""",
            (interface_id, current["sampled_at"], metric_id, consecutive),
        ).fetchall()
        # Preserve the last confirmed basis while the new one is still being checked.
        continuous = len(recent) == consecutive and all(
            usable(row) and row["speed_bps"] == current["speed_bps"]
            and row["reference_source"] == current["reference_source"] for row in recent
        ) and all(newer["interval_start"] == older["sampled_at"] for newer, older in zip(recent, recent[1:]))
        if not high:
            if changed:
                stable_low = continuous and all(
                    max(row["in_util_pct"], row["out_util_pct"]) < threshold_pct for row in recent)
                if not stable_low:
                    prior["summary"] = (f"接口 {interface_id} 参考带宽或来源已变化，"
                                        f"等待连续 {consecutive} 个有效低利用率区间复核。")
                    db.execute("UPDATE risks SET evidence=? WHERE risk_id=?", (encode(prior), opened["risk_id"]))
                    return opened["risk_id"]
                evidence.update(previous_reference_bps=prior.get("reference_speed_bps"),
                                previous_reference_source=prior.get("reference_source"),
                                review_metric_ids=[row["metric_id"] for row in reversed(recent)],
                                resolution_reason="reference_reassessed")
                reason = (f"参考带宽或来源变化后，按新基准连续 {consecutive} 个有效区间低于 "
                          f"{threshold_pct}%，解除风险。此结果不能证明实际流量下降。")
            else:
                evidence["resolution_reason"] = "utilization_below_threshold"
                reason = f"同一参考带宽下，当前有效采样 #{metric_id} 的双向利用率均低于 {threshold_pct}%，风险解除。"
            evidence.update(summary=f"接口 {interface_id} {reason}", resolution=reason,
                            trigger_metric_ids=prior.get("consecutive_metric_ids", []))
            db.execute("UPDATE risks SET state='resolved',last_seen=?,resolved_at=?,evidence=? WHERE risk_id=?",
                       (current["sampled_at"], current["sampled_at"], encode(evidence), opened["risk_id"]))
            record_risk_event(db, opened["risk_id"], "resolved", opened["state"], "resolved",
                              "system", current["sampled_at"], reason)
            return opened["risk_id"]
        sustained = continuous and all(
            max(row["in_util_pct"], row["out_util_pct"]) >= threshold_pct for row in recent)
        if not sustained:
            if opened and prior.pop("summary", None):
                db.execute("UPDATE risks SET evidence=? WHERE risk_id=?", (encode(prior), opened["risk_id"]))
            return opened["risk_id"] if opened else None
        evidence["consecutive_metric_ids"] = [row["metric_id"] for row in reversed(recent)]
        if opened:
            db.execute("UPDATE risks SET last_seen=?,evidence=? WHERE risk_id=?",
                       (current["sampled_at"], encode(evidence), opened["risk_id"]))
            return opened["risk_id"]
        risk_id = db.execute(
            """INSERT INTO risks(device_id,rule_id,level,state,first_seen,last_seen,
               resolved_at,evidence,data_source) VALUES (?,?,'warning','open',?,?,NULL,?,'live')""",
            (device_id, rule, current["sampled_at"], current["sampled_at"], encode(evidence)),
        ).lastrowid
        record_risk_event(db, risk_id, "created", None, "open", "system", current["sampled_at"],
                          f"接口 {interface_id} 连续 {consecutive} 个有效采样利用率达到 {threshold_pct}%；"
                          "仅表示相对于参考带宽的高负载，不能据此确认拥塞或攻击来源")
        return risk_id
