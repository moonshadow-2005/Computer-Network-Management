"""Readiness must check the real gateway contract, without exposing credentials."""
import io
import json

import pytest
from deploy import direct_dashboard


@pytest.mark.parametrize('change,expected', [
    ({}, True),
    ({'database': 'error'}, False),
    ({'live_enabled': False}, False),
    ({'authenticated': False}, False),
    ({'marker': None}, False),
    ({'status': 'error'}, False),
])
def test_ready_requires_health_and_local_authorization(monkeypatch, change, expected):
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            auth = request.full_url.endswith('/auth/status')
            data = {'authenticated': change.get('authenticated', True)} if auth else {
                'database': change.get('database', 'ok'),
                'live_enabled': change.get('live_enabled', True)}
            response = io.BytesIO(json.dumps({'status': change.get('status', 'ok'), 'data': data}).encode())
            # Only the auth response has the gateway marker in the real contract.
            response.headers = {'X-NMS-Local-Gateway': change.get('marker', '1')} if auth else {}
            return response

    monkeypatch.setattr(direct_dashboard, 'build_opener', lambda *_args: Opener())
    assert direct_dashboard.ready() is expected
    assert all(request.get_header('X-admin-token') is None for request in requests)
    assert all(request.full_url.startswith('http://127.0.0.1:8000/') for request in requests)


def test_quiet_configuration_failure_does_not_disclose_exception(monkeypatch, capsys):
    def fail():
        raise RuntimeError('private credential context')
    monkeypatch.setattr(direct_dashboard, 'configuration', fail)
    monkeypatch.setattr('sys.argv', ['direct_dashboard.py', 'check', '--quiet'])
    assert direct_dashboard.main() == 1
    assert capsys.readouterr() == ('', '')
