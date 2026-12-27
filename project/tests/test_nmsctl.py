"""nmsctl 只读 CLI 的单元测试：全部用注入的假传输，不连网、不依赖端口。"""

from __future__ import annotations

import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import nmsctl  # noqa: E402

FIXED_NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)


class FakeTransport(nmsctl.Transport):
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, url, headers, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "timeout": timeout})
        return self.handler(method, url, headers)


def run(args, handler, *, env=None, now=None, cwd=None, monkeypatch=None):
    transport = FakeTransport(handler)
    out, err = io.StringIO(), io.StringIO()
    if cwd is not None:
        assert monkeypatch is not None
        monkeypatch.chdir(cwd)
    code = nmsctl.main(
        args,
        transport=transport,
        stdout=out,
        stderr=err,
        env={} if env is None else env,
        now=now or (lambda: FIXED_NOW),
    )
    return code, out.getvalue(), err.getvalue(), transport


def envelope(data, *, source="sample", request_id="req-1"):
    return {
        "request_id": request_id,
        "status": "ok",
        "data_source": source,
        "generated_at": "2026-12-08T03:00:00Z",
        "data": data,
        "error": None,
    }


def error_envelope(code, message, *, request_id="req-2", details=None):
    return {
        "request_id": request_id,
        "status": "error",
        "data_source": "none",
        "generated_at": "2026-12-08T03:00:00Z",
        "data": None,
        "error": {"code": code, "message": message, "details": details or {}},
    }


def response(status, body, headers=None):
    if isinstance(body, (dict, list)):
        body = json.dumps(body)
    return nmsctl.HttpResponse(status, headers or {}, body)


def path_of(url):
    from urllib.parse import urlsplit

    return urlsplit(url).path


def query_of(url):
    from urllib.parse import parse_qs, urlsplit

    return parse_qs(urlsplit(url).query)


# ---------------------------------------------------------------------------
# 基础信封与错误分类
# ---------------------------------------------------------------------------


def test_health_returns_read_only_envelope():
    def handler(method, url, headers):
        assert method == "GET"
        return response(200, envelope({"database": "ok", "version": "0.6.0", "live_enabled": False}))

    code, out, err, transport = run(["health"], handler)
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == "health"
    assert payload["request_id"] == "req-1"
    assert payload["data_source"] == "sample"
    assert payload["retrieved_at"].endswith("Z")
    assert payload["data"]["database"] == "ok"
    assert transport.calls[0]["method"] == "GET"
    assert transport.calls[0]["url"].startswith("http://127.0.0.1:8011/api/v1/health")

    lowered = {key.lower(): value for key, value in transport.calls[0]["headers"].items()}
    assert "x-admin-token" not in lowered
    assert "authorization" not in lowered
    assert "cookie" not in lowered


def test_not_found_uses_both_envelope_and_detail_shapes():
    def handler(method, url, headers):
        return response(404, {"detail": "没有这条风险"})

    code, out, err, _transport = run(["risk", "99"], handler)
    assert code == 4
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error"]["kind"] == "not_found"
    assert payload["error"]["status"] == 404
    assert "没有这条风险" in payload["error"]["message"]

    def envelope_handler(method, url, headers):
        return response(404, error_envelope("NOT_FOUND", "risk 99 not found"))

    code, out, _err, _transport = run(["risk", "99"], envelope_handler)
    assert code == 4
    assert json.loads(out)["error"]["kind"] == "not_found"


def test_invalid_request_maps_to_exit_2_and_keeps_detail_message():
    def handler(method, url, headers):
        detail = [
            {"loc": ["query", "limit"], "msg": "Input should be less than or equal to 500"}
        ]
        return response(422, {"detail": detail})

    code, out, _err, _transport = run(["devices", "--limit", "500"], handler)
    assert code == 2
    payload = json.loads(out)
    assert payload["error"]["kind"] == "invalid_argument"
    assert "less than or equal to 500" in payload["error"]["message"]
    assert "query.limit" in payload["error"]["message"]


def test_network_failure_is_retryable_exit_7():
    def handler(method, url, headers):
        raise nmsctl.TransportError("connection refused")

    code, out, _err, _transport = run(["health"], handler)
    assert code == 7
    payload = json.loads(out)
    assert payload["error"]["kind"] == "network"
    assert payload["error"]["retryable"] is True
    assert "connection refused" in payload["error"]["message"]


def test_rate_limited_keeps_retry_after():
    def handler(method, url, headers):
        return response(
            429,
            error_envelope("RATE_LIMITED", "写操作过于频繁"),
            {"Retry-After": "7"},
        )

    code, out, _err, _transport = run(["health"], handler)
    assert code == 6
    payload = json.loads(out)
    assert payload["error"]["kind"] == "rate_limited"
    assert payload["error"]["retryable"] is True
    assert payload["error"]["retry_after"] == 7


# ---------------------------------------------------------------------------
# 时间窗、分页、CSV、--out
# ---------------------------------------------------------------------------


def test_brief_default_window_is_24h_and_sections_survive_partial_failure():
    def handler(method, url, headers):
        if path_of(url) == "/api/v1/overview":
            return response(503, error_envelope("NOT_READY", "overview 不可用"))
        return response(200, envelope({"items": [], "total": 0, "limit": 5, "offset": 0}))

    code, out, _err, transport = run(["brief"], handler)
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert set(payload["sections"]) == {
        "health",
        "overview",
        "active_events",
        "open_risks",
        "scan_status",
        "latest_run",
    }
    assert payload["sections"]["overview"] is None
    assert payload["warnings"][0]["section"] == "overview"
    assert payload["warnings"][0]["status"] == 503
    assert payload["window"]["from"] == "2026-12-07T12:00:00Z"
    assert payload["window"]["to"] == "2026-12-08T12:00:00Z"

    events_calls = [call for call in transport.calls if path_of(call["url"]) == "/api/v1/events"]
    assert events_calls
    query = query_of(events_calls[0]["url"])
    assert query["state"] == ["active"]
    assert query["limit"] == ["5"]
    assert query["from"] == ["2026-12-07T12:00:00Z"]
    assert query["to"] == ["2026-12-08T12:00:00Z"]


def test_brief_all_sections_failing_returns_7():
    def handler(method, url, headers):
        return response(503, error_envelope("NOT_READY", "全部不可用"))

    code, out, _err, _transport = run(["brief"], handler)
    assert code == 7
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error"]["kind"] == "unavailable"
    assert payload["error"]["retryable"] is True


def test_brief_full_failure_never_overwrites_successful_snapshot(tmp_path):
    target = tmp_path / "brief.json"
    args = ["brief", "--out", str(target)]
    code, out, _, _ = run(args, lambda *_: response(200, envelope({"items": []})))
    assert code == 0 and json.loads(out)["ok"]
    previous = target.read_bytes()
    code, out, _, calls = run(args, lambda *_: response(503, error_envelope("NOT_READY", "offline")))
    assert code == 7 and len(calls.calls) == 6
    assert not json.loads(out)["ok"]
    assert target.read_bytes() == previous


def test_evidence_specific_pagination_and_preview_bounds():
    def handler(*args):
        return response(200, envelope({"items": [], "total": 0}))

    code, out, _, transport = run(["evidence", "--help"], handler)
    assert code == 0 and "最大 100" in out and not transport.calls
    code, _, _, transport = run(["evidence", "9", "--limit", "100"], handler)
    assert code == 0 and query_of(transport.calls[0]["url"])["limit"] == ["100"]
    for args in (["evidence", "9", "--limit", "101"], ["events", "--evidence-limit", "51"],
                 ["event", "9", "--evidence-limit", "-1"]):
        code, _, _, transport = run(args, handler)
        assert code == 2 and not transport.calls
    code, _, _, transport = run(["events", "--limit", "500", "--evidence-limit", "0"], handler)
    assert code == 0 and query_of(transport.calls[0]["url"])["evidence_limit"] == ["0"]


def test_pagination_has_more_and_window_conversion():
    def handler(method, url, headers):
        return response(200, envelope({"items": [{"event_id": index} for index in range(5)], "total": 12}))

    code, out, _err, transport = run(
        ["events", "--state", "active", "--since", "30m", "--limit", "5"], handler
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["data"]["has_more"] is True
    query = query_of(transport.calls[0]["url"])
    assert query["limit"] == ["5"]
    assert query["offset"] == ["0"]
    assert query["from"] == ["2026-12-08T11:30:00Z"]
    assert query["to"] == ["2026-12-08T12:00:00Z"]


def test_time_arguments_validate_pairs_and_iso_timezone():
    seen = []

    def handler(method, url, headers):
        seen.append(url)
        return response(200, envelope({"items": [], "total": 0}))

    code, out, _err, _transport = run(["events", "--since", "24x"], handler)
    assert code == 2 and out == ""
    code, out, _err, _transport = run(["traffic", "--interface", "r:1"], handler)
    assert code == 2 and out == ""
    code, out, _err, _transport = run(
        ["traffic", "--interface", "r:1", "--from", "2026-12-01T00:00:00+08:00"], handler
    )
    assert code == 2 and out == ""
    code, _out, _err, transport = run(
        [
            "traffic",
            "--interface",
            "r:1",
            "--from",
            "2026-12-01T00:00:00+08:00",
            "--to",
            "2026-12-01T01:00:00+08:00",
        ],
        handler,
    )
    assert code == 0
    query = query_of(transport.calls[0]["url"])
    assert query["from"] == ["2026-11-30T16:00:00Z"]
    assert query["to"] == ["2026-11-30T17:00:00Z"]


def test_csv_json_cells_formula_guard_and_bom():
    items = [{"event_id": 1, "evidence": {"a": 1}, "note": "=cmd"}]

    def handler(method, url, headers):
        return response(200, envelope({"items": items, "total": 1, "limit": 50, "offset": 0}))

    code, out, err, _transport = run(["events", "--format", "csv"], handler)
    assert code == 0
    assert "\ufeff" not in out
    lines = out.splitlines()
    assert lines[0] == "event_id,evidence,note"
    assert '"{""a"":1}"' in lines[1]
    assert "'=cmd" in lines[1]
    meta = json.loads(err.strip())
    assert meta["command"] == "events"
    assert meta["ok"] is True

    code, out, _err, _transport = run(["events", "--format", "csv", "--bom"], handler)
    assert code == 0
    assert out.startswith("\ufeff")


@pytest.mark.parametrize("bom", [False, True])
def test_out_csv_matches_stream_with_optional_bom_and_exact_size(tmp_path, bom):
    def handler(*args):
        return response(200, envelope({"items":[{"event_id":7, "note":"=需核对"}], "total":1}))

    target = tmp_path / "events.csv"
    args = ["events", "--since", "24h", "--format", "csv"]
    if bom:
        args.append("--bom")
    code, stream, _, _ = run(args, handler)
    assert code == 0
    code, out, err, _ = run([*args, "--out", str(target)], handler)
    assert code == 0
    raw = target.read_bytes()
    assert raw == stream.encode("utf-8")
    assert raw.startswith(b"\xef\xbb\xbf") == bom
    assert raw.decode("utf-8-sig").splitlines() == ["event_id,note", "7,'=需核对"]
    assert json.loads(out) == {"ok":True, "path":str(target), "bytes":len(raw)}
    assert json.loads(err)["data_source"] == "sample"


@pytest.mark.parametrize("subcommand", [["traffic", "--interface", "host-1:2"], ["traffic-pairs"]])
def test_export_csv_preserves_server_crlf_and_writes_only_one_bom(tmp_path, subcommand):
    content = "\ufefffrom,to\r\n甲,乙\r\n"
    target = tmp_path / "traffic.csv"
    code, out, _, _ = run(
        ["export", *subcommand, "--since", "30m", "--bom", "--out", str(target)],
        lambda *_: response(200, content),
    )
    assert code == 0
    assert target.read_bytes() == content.encode("utf-8")
    assert json.loads(out)["bytes"] == target.stat().st_size


@pytest.mark.parametrize("command,data,expected", [
    ("health", {"database":"ok", "live_enabled":False}, ["database", "ok", "live_enabled", "false"]),
    ("overview", {"counts":{"active_events":2}}, ["counts", "active_events", "2"]),
    ("events", {"items":[], "total":0}, ["无记录"]),
])
def test_table_output_handles_object_and_empty_page(tmp_path, command, data, expected):
    target = tmp_path / "report.txt"
    handler = lambda *_: response(200, envelope(data))
    code, text, _, _ = run([command, "--table"], handler)
    assert code == 0 and all(value in text for value in expected)
    code, meta, _, _ = run([command, "--table", "--out", str(target)], handler)
    assert code == 0 and json.loads(meta)["bytes"] == target.stat().st_size
    assert target.read_text(encoding="utf-8") == text


def test_out_writes_full_envelope_and_prints_only_meta(tmp_path):
    def handler(method, url, headers):
        return response(200, envelope({"items": [], "total": 0, "limit": 50, "offset": 0}))

    target = tmp_path / "result.json"
    code, out, _err, _transport = run(["devices", "--out", str(target)], handler)
    assert code == 0
    meta = json.loads(out.strip())
    assert meta["ok"] is True
    assert meta["path"] == str(target)
    assert meta["bytes"] > 0
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["command"] == "devices"
    assert saved["url"].startswith("http://127.0.0.1:8011/api/v1/devices")


def test_out_is_not_written_when_request_fails(tmp_path):
    def handler(method, url, headers):
        return response(404, error_envelope("NOT_FOUND", "设备不存在"))

    target = tmp_path / "failed.json"
    code, out, _err, _transport = run(["devices", "--out", str(target)], handler)
    assert code == 4
    payload = json.loads(out)
    assert payload["ok"] is False
    assert not target.exists()


# ---------------------------------------------------------------------------
# 只读约束、环境变量与本地命令
# ---------------------------------------------------------------------------


def test_no_write_or_token_arguments_and_get_only():
    calls = []

    def handler(method, url, headers):
        calls.append(method)
        return response(200, envelope({"items": [], "total": 0}))

    code, _out, _err, _transport = run(["devices"], handler)
    assert code == 0
    assert calls == ["GET"]

    code, out, _err, _transport = run(["devices", "--token", "secret"], handler)
    assert code == 2
    assert out == ""
    assert "令牌" in _err

    code, out, _err, _transport = run(["api", "get", "/api/v1/health"], handler)
    assert code == 2
    assert "未知命令" in _err


def test_schema_and_skill_are_local_even_from_other_cwd(tmp_path, monkeypatch):
    calls = []

    def handler(method, url, headers):
        calls.append(url)
        return response(200, envelope({"items": []}))

    skill_file = tmp_path / "SKILL.md"
    skill_file.write_text("# 测试技能\n只用 GET。\n", encoding="utf-8")
    monkeypatch.setattr(nmsctl, "SKILL_FILE", skill_file)

    code, out, _err, _transport = run(["schema"], handler)
    assert code == 0
    schema = json.loads(out)
    assert schema["read_only"] is True
    names = {command["name"] for command in schema["commands"]}
    assert {"health", "brief", "schema", "skill", "export traffic", "export traffic-pairs"} <= names
    assert schema["commands"][0]["method"] == "GET"
    assert calls == []

    code, out, _err, _transport = run(["skill"], handler, cwd=tmp_path, monkeypatch=monkeypatch)
    assert code == 0
    assert out == "# 测试技能\n只用 GET。\n"
    assert calls == []


def test_env_overrides_default_url_and_timeout_validation():
    seen = {}

    def handler(method, url, headers):
        seen["url"] = url
        return response(200, envelope({"database": "ok"}))

    code, out, _err, transport = run(
        ["health", "--timeout", "30"], handler, env={"NMS_URL": "http://nms.example:9000/"}
    )
    assert code == 0
    assert seen["url"] == "http://nms.example:9000/api/v1/health"
    assert transport.calls[0]["timeout"] == 30

    code, out, _err, _transport = run(["health"], handler, env={"NMS_URL": "ftp://bad"})
    assert code == 2
    assert out == ""

    code, out, _err, _transport = run(["health"], handler, env={"NMS_TIMEOUT": "999"})
    assert code == 2
    assert out == ""


@pytest.mark.parametrize("base_url", [
    "https://reader:fixture-secret@example.invalid",
    "http://fixture-secret@example.invalid",
    "http://reader%3Afixture-secret%40example.invalid",
    "http://reader:fixture-secret@[broken",
    "http://example.invalid:fixture-secret",
    "ftp://reader:fixture-secret@example.invalid",
    "http://example.invalid?password=fixture-secret",
])
def test_invalid_base_url_does_not_leak_to_network_logs_or_files(tmp_path, base_url):
    target = tmp_path / "sensitive.json"
    code, out, err, transport = run(
        ["events", "--verbose", "--out", str(target)],
        lambda *_: response(200, envelope({"items":[]})),
        env={"NMS_URL":base_url},
    )
    assert code == 2 and "NMS_URL" in err
    assert "fixture-secret" not in out + err
    assert not transport.calls and not target.exists()


def test_unknown_shared_flag_and_help_do_not_network():
    def handler(method, url, headers):
        raise AssertionError("不应发请求")

    code, out, _err, _transport = run(["devices", "--nope"], handler)
    assert code == 2

    code, out, _err, _transport = run(["--help"], handler)
    assert code == 0
    assert "nmsctl" in out and "只读" in out

    code, out, _err, _transport = run(["traffic", "--help"], handler)
    assert code == 0
    assert "计费管理" in out and "--from" in out


def test_traffic_matrix_is_read_only_and_retains_scope_metadata():
    def handler(method, url, headers):
        assert method == "GET" and "/api/v1/traffic/matrix?" in url
        return response(200, envelope({"configured": False, "items": [], "kind": "flows",
                                       "network_total_available": False}))

    code, out, _, transport = run(["traffic-matrix", "--kind", "flows", "--since", "1h"], handler)
    assert code == 0
    assert json.loads(out)["data"]["configured"] is False
    query = query_of(transport.calls[0]["url"])
    assert query["kind"] == ["flows"] and query["source"] == ["live"]
    assert "from" in query and "to" in query
    for args in ([], ["--kind", "other", "--since", "1h"]):
        code, _, _, transport = run(["traffic-matrix", *args], handler)
        assert code == 2 and not transport.calls
