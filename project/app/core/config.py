from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    db_path: Path = ROOT / "data" / "nms.sqlite3"
    snmp_community: str | None = None
    poll_interval_s: float = 0
    snmp_timeout_s: float = 1.5
    ping_timeout_s: int = 3
    max_interfaces: int = 16
    max_routes: int = 64
    max_addresses: int = 64
    fault_threshold: int = 3
    enable_live: bool = False
    enable_service_probe: bool = False
    enable_iperf3: bool = False
    enable_iperf_drill: bool = False
    iperf_ssh_user: str = "test-user"
    iperf_ssh_key: Path | None = None
    iperf_allowed_devices: tuple[str, ...] = ("host-1", "host-2", "host-3")

    flow_archive: Path | None = None
    flow_replay: Path | None = None
    remediation_lab: bool = False
    recover_collector: bool = False
    auto_recover_collector: bool = False
    flow_csv: Path | None = None
    pulse_interval_s: int = 0
    witness_file: Path | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=Path(os.environ.get("NMS_DB", str(ROOT / "data" / "nms.sqlite3"))),
            flow_archive=Path(os.environ["NMS_FLOW_ARCHIVE"]) if os.environ.get("NMS_FLOW_ARCHIVE") else None,
            flow_replay=Path(os.environ["NMS_FLOW_REPLAY"]) if os.environ.get("NMS_FLOW_REPLAY") else None,
            remediation_lab=os.getenv("NMS_REMEDIATION_LAB") == "1",
            recover_collector=os.getenv("NMS_COLLECTOR_RECOVERY") == "1",
            auto_recover_collector=os.getenv("NMS_AUTO_RECOVER_COLLECTOR") == "1",
            pulse_interval_s=int(os.getenv("NMS_PULSE_INTERVAL") or 0),
            witness_file=Path(os.environ["NMS_WITNESS_FILE"]) if os.getenv("NMS_WITNESS_FILE") else None,
            flow_csv=Path(os.environ["NMS_FLOW_CSV"]) if os.environ.get("NMS_FLOW_CSV") else None,
            snmp_community=os.environ.get("NMS_SNMP_COMMUNITY") or None,
            poll_interval_s=max(0.0, float(os.environ.get("NMS_POLL_INTERVAL", "0"))),
            snmp_timeout_s=max(0.2, float(os.environ.get("NMS_SNMP_TIMEOUT", "1.5"))),
            ping_timeout_s=max(1, int(os.environ.get("NMS_PING_TIMEOUT", "3"))),
            max_interfaces=max(1, min(64, int(os.environ.get("NMS_MAX_INTERFACES", "16")))),
            max_routes=max(1, min(128, int(os.environ.get("NMS_MAX_ROUTES", "64")))),
            max_addresses=max(1, min(128, int(os.environ.get("NMS_MAX_ADDRESSES", "64")))),
            fault_threshold=max(1, int(os.environ.get("NMS_FAULT_THRESHOLD", "3"))),
            enable_live=os.environ.get("NMS_ENABLE_LIVE") == "1",
            enable_service_probe=os.environ.get("NMS_ENABLE_SERVICE_PROBE") == "1",
            enable_iperf_drill=os.getenv("NMS_ENABLE_IPERF_DRILL") == "1",
            enable_iperf3=os.environ.get("NMS_ENABLE_IPERF3") == "1",
            iperf_ssh_user=os.environ.get("NMS_IPERF_SSH_USER", "test-user"),
            iperf_ssh_key=Path(os.environ["NMS_IPERF_SSH_KEY"]) if os.environ.get("NMS_IPERF_SSH_KEY") else None,
            iperf_allowed_devices=tuple(x.strip() for x in os.environ.get("NMS_IPERF_ALLOWED_DEVICES", "host-1,host-2,host-3").split(',') if x.strip()),
        )
