"""The team launcher issues credentials for the local sample only."""

import io
import os
import sys

import dotenv
import pytest
import uvicorn

from app import demo
from tools import start_local_dev


def terminal(monkeypatch, stdin=True, stdout=True):
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: stdin)
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(output, "isatty", lambda: stdout)
    return output


def test_development_restarts_with_independent_token_and_local_database(tmp_path, monkeypatch):
    output = terminal(monkeypatch)
    sample = tmp_path / "local.sqlite3"
    monkeypatch.setattr(demo, "LOCAL_TEST_DB", sample)
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setenv("NMS_API_TOKEN", "inherited-placeholder")
    monkeypatch.setenv("NMS_DB", str(tmp_path / "live.sqlite3"))
    flags = ("NMS_ENABLE_LIVE", "NMS_ENABLE_SERVICE_PROBE", "NMS_ENABLE_IPERF3", "NMS_POLL_INTERVAL")
    for key in flags:
        monkeypatch.setenv(key, "1")
    starts = []

    def server(app, host, port, workers):
        assert app == "app.main:app" and host == "127.0.0.1" and workers == 1
        assert os.environ["NMS_DB"] == str(sample.resolve())
        assert all(os.environ[key] == "0" for key in flags)
        starts.append((port, os.environ["NMS_API_TOKEN"]))

    monkeypatch.setattr(uvicorn, "run", server)
    assert start_local_dev.main([]) == start_local_dev.main(["--port", "8123"]) == 0
    assert [port for port, _ in starts] == [8001, 8123]
    assert starts[0][1] != starts[1][1]
    assert "inherited-placeholder" not in output.getvalue()
    for _, token in starts:
        assert len(token) >= 32 and output.getvalue().splitlines().count(token) == 1
    assert sample.exists() and not (tmp_path / "live.sqlite3").exists()


@pytest.mark.parametrize("stdin,stdout", [(False, True), (True, False)])
def test_no_token_for_redirected_streams(monkeypatch, stdin, stdout):
    output = terminal(monkeypatch, stdin, stdout)
    monkeypatch.setattr(start_local_dev.secrets, "token_urlsafe", lambda n: pytest.fail("unexpected token"))
    with pytest.raises(SystemExit) as error:
        start_local_dev.main([])
    assert error.value.code == 2 and not output.getvalue()


@pytest.mark.parametrize("args", [
    ["--mode", "live"], ["--db", "other.sqlite3"], ["--host", "0.0.0.0"],
    ["--port", "0"], ["--port", "65536"],
])
def test_cannot_change_local_mode(monkeypatch, args):
    output = terminal(monkeypatch)
    with pytest.raises(SystemExit) as error:
        start_local_dev.main(args)
    assert error.value.code == 2 and not output.getvalue()
