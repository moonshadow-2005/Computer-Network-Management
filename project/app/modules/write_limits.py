"""Write-path rate limits.

The write endpoints (acknowledge, baseline save/delete, probe, iperf3, collect)
are protected by a management token. Without a limit a wrong token can be
retried indefinitely, and a stolen token can drive noisy write traffic. This
module adds a small per-actor sliding window for every write scope.

Design notes:

* Limits are per scope and per actor. The actor is derived from the token
  (sha256 prefix) so rotating the token starts from a clean counter.
* Counters live in this process's memory. Restarting the service resets them;
  the configuration itself is persisted in the ``metadata`` table of the
  SQLite database, so it is backed up and migrated together with the rest of
  the data and there is no second source of truth to drift.
* Only write requests are counted. GET requests are not limited here.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import deque
from typing import Any

from app.core.db import Database, utc_now

# Scope identifiers are part of the API contract: changing them breaks saved
# configurations. Add new scopes instead of renaming the existing ones.
SCOPES: dict[str, dict[str, Any]] = {
    "remediation": {"label": "处置确认与演练", "note": "处置计划、执行、验证与回滚", "limit": 30, "window_s": 60},
    "events_ack": {"label": "故障告警确认", "note": "确认故障告警（POST /events/{id}/acknowledge）",
                   "limit": 30, "window_s": 60},
    "risks_ack": {"label": "风险确认", "note": "确认风险记录（POST /risks/{id}/acknowledge）",
                  "limit": 30, "window_s": 60},
    "baselines": {"label": "服务基线保存 / 删除", "note": "POST/DELETE /service-baselines",
                  "limit": 20, "window_s": 60},
    "probe": {"label": "服务探测", "note": "POST /security/probe", "limit": 6, "window_s": 60},
    "iperf": {"label": "测速任务", "note": "创建与取消 iperf3 任务", "limit": 6, "window_s": 60},
    "collect": {"label": "手动采集", "note": "POST /collect", "limit": 6, "window_s": 60},
    "settings": {"label": "修改限流与接口参考带宽", "note": "PUT /settings/write-limits 和 /interfaces/reference-speed",
                 "limit": 10, "window_s": 60},
}

METADATA_KEY = "write_rate_limits"
PERSISTENCE_NOTE = ("配置保存在数据库 metadata 表（随库备份与迁移），本服务没有单独的配置文件；"
                    "计数在进程内存中，重启或切换令牌后重新计数。")


def actor_id(token: str) -> str:
    """Stable, non-reversible actor label for logs and counters."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


class RateLimited(Exception):
    def __init__(self, scope: str, limit: int, window_s: int, retry_after: int):
        self.scope = scope
        self.limit = limit
        self.window_s = window_s
        self.retry_after = retry_after
        label = SCOPES.get(scope, {}).get("label", scope)
        super().__init__(f"写操作过于频繁：{label} 每 {window_s} 秒最多 {limit} 次，"
                         f"请约 {retry_after} 秒后再试（按管理令牌分别计数）。")


def _defaults() -> dict[str, Any]:
    return {
        "global_enabled": True,
        "scopes": {name: {"enabled": True, "limit": spec["limit"], "window_s": spec["window_s"]}
                   for name, spec in SCOPES.items()},
        "updated_at": None,
        "updated_by": None,
    }


def _validate_scope(name: str, item: Any) -> dict[str, Any]:
    if name not in SCOPES:
        raise ValueError(f"未知的限流范围：{name}")
    if not isinstance(item, dict):
        raise ValueError(f"限流范围 {name} 必须是对象")
    try:
        enabled = bool(item.get("enabled", True))
        limit = int(item["limit"])
        window_s = int(item["window_s"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"限流范围 {name} 需要整数 limit 和 window_s") from exc
    if not 1 <= limit <= 1000:
        raise ValueError(f"限流范围 {name} 的 limit 必须在 1 到 1000 之间")
    if not 1 <= window_s <= 3600:
        raise ValueError(f"限流范围 {name} 的 window_s 必须在 1 到 3600 之间")
    return {"enabled": enabled, "limit": limit, "window_s": window_s}


class WriteLimiter:
    def __init__(self, database: Database, clock=time.monotonic):
        self._database = database
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], deque[float]] = {}
        self._config: dict[str, Any] | None = None

    # -- configuration ---------------------------------------------------
    def _load(self) -> dict[str, Any]:
        config = _defaults()
        try:
            row = self._database.row("SELECT value FROM metadata WHERE key=?", (METADATA_KEY,))
        except Exception:  # pragma: no cover - only before initialize()
            row = None
        if row:
            try:
                stored = json.loads(row["value"])
            except (TypeError, ValueError):
                stored = None
            if isinstance(stored, dict):
                config["global_enabled"] = bool(stored.get("global_enabled", True))
                for name, item in (stored.get("scopes") or {}).items():
                    try:
                        config["scopes"][name] = _validate_scope(name, item)
                    except ValueError:
                        continue
                config["updated_at"] = stored.get("updated_at")
                config["updated_by"] = stored.get("updated_by")
        return config

    def _current(self) -> dict[str, Any]:
        if self._config is None:
            self._config = self._load()
        return self._config

    @staticmethod
    def _view(config: dict[str, Any]) -> dict[str, Any]:
        return {
            "global_enabled": config["global_enabled"],
            "scopes": [
                {"scope": name, "label": spec["label"], "note": spec["note"],
                 "enabled": config["scopes"][name]["enabled"],
                 "limit": config["scopes"][name]["limit"],
                 "window_s": config["scopes"][name]["window_s"],
                 "default_limit": spec["limit"], "default_window_s": spec["window_s"]}
                for name, spec in SCOPES.items()
            ],
            "updated_at": config["updated_at"],
            "updated_by": config["updated_by"],
            "persistence": PERSISTENCE_NOTE,
            "note": ("仅对 POST、PUT、DELETE 写操作按管理令牌分别计数，GET 不计数。"
                     "默认值用于“恢复默认”按钮，保存后生效。"),
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._view(self._current())

    def update(self, payload: dict[str, Any], actor: str) -> dict[str, Any]:
        """Merge and persist a configuration.

        ``payload`` may contain ``global_enabled`` and a ``scopes`` mapping; a
        scope may be partial, in which case its missing fields keep the
        current value. Unknown scopes and out-of-range numbers are rejected
        with ``ValueError`` so the API can answer 422 without touching stored
        state.
        """
        if not isinstance(payload, dict):
            raise ValueError("限流配置必须是 JSON 对象")
        scopes = payload.get("scopes")
        if scopes is not None and not isinstance(scopes, dict):
            raise ValueError("scopes 必须是对象")
        with self._lock:
            config = self._current()
            candidate = {
                "global_enabled": config["global_enabled"],
                "scopes": {name: dict(item) for name, item in config["scopes"].items()},
            }
            if "global_enabled" in payload and payload["global_enabled"] is not None:
                candidate["global_enabled"] = bool(payload["global_enabled"])
            for name, item in (scopes or {}).items():
                merged = dict(candidate["scopes"].get(name, {}))
                merged.update(item if isinstance(item, dict) else {"__invalid__": item})
                candidate["scopes"][name] = _validate_scope(name, {k: v for k, v in merged.items()
                                                                   if k != "__invalid__"})
            candidate["updated_at"] = utc_now()
            candidate["updated_by"] = actor
            stored = {"global_enabled": candidate["global_enabled"],
                      "scopes": candidate["scopes"],
                      "updated_at": candidate["updated_at"],
                      "updated_by": candidate["updated_by"]}
            with self._database.connect() as db:
                db.execute("INSERT INTO metadata(key,value) VALUES (?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (METADATA_KEY, json.dumps(stored, ensure_ascii=False)))
            self._config = candidate
            return self._view(candidate)

    # -- enforcement -----------------------------------------------------
    def check(self, actor: str, scope: str) -> None:
        with self._lock:
            config = self._current()
            if not config["global_enabled"] or scope not in config["scopes"]:
                return
            rule = config["scopes"][scope]
            if not rule["enabled"]:
                return
            now = self._clock()
            window = rule["window_s"]
            hits = self._hits.setdefault((actor, scope), deque())
            while hits and now - hits[0] >= window:
                hits.popleft()
            if len(hits) >= rule["limit"]:
                retry_after = max(1, math.ceil(window - (now - hits[0])))
                raise RateLimited(scope, rule["limit"], window, retry_after)
            hits.append(now)
