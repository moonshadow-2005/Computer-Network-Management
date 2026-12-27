"""Windows loopback gateway using this workstation's pinned SSH configuration.

The optional Paramiko client lives in ignored local data, not in the DEV bundle.
Start detaches from the invoking console/job; serve keeps the HTTP entry alive
while reconnecting after network interruptions. Credentials never enter argv.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import select
import socket
from contextlib import ExitStack
import socketserver
import subprocess
import sys
import threading
import time
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / 'data' / 'local-dashboard'
HOST = '240a:a019::100'


def configuration():
    if os.name != 'nt':
        raise RuntimeError('Windows Python is required.')
    sys.path.insert(0, str(ROOT / 'data/host-discovery/ssh-client'))
    import paramiko
    from local_gateway import load_token
    token = load_token()
    known = ROOT / 'data/known_hosts_windows'
    keys = paramiko.HostKeys(str(known))
    if not keys.lookup(HOST):
        raise RuntimeError('The pinned DEV host key is missing.')
    documents = list((ROOT.parent / '本地资料/课程原件').glob('*Markdown*.md'))
    if len(documents) != 1:
        raise RuntimeError('Expected one locally configured course document.')
    lines = documents[0].read_text(encoding='utf-8-sig').splitlines()
    if len(lines) <= 62 or '第2组' not in lines[62] or '：' not in lines[62]:
        raise RuntimeError('Local course login format is not recognized.')
    password = lines[62].split('：', 1)[1].strip()
    if not password:
        raise RuntimeError('Local course login is empty.')
    return paramiko, known, password, token


class Connection:
    def __init__(self, paramiko, known, password):
        self.paramiko, self.known, self.password = paramiko, known, password
        self.client = None
        self.lock = threading.Lock()
        self.stopped = threading.Event()

    def connect(self):
        with self.lock:
            if self.client and self.client.get_transport() and self.client.get_transport().is_active():
                return
            if self.client:
                self.client.close()
            client = self.paramiko.SSHClient()
            client.load_host_keys(str(self.known))
            client.set_missing_host_key_policy(self.paramiko.RejectPolicy())
            try:
                client.connect(HOST, username='root', password=self.password,
                               look_for_keys=False, allow_agent=False, timeout=10,
                               banner_timeout=10, auth_timeout=10)
                client.get_transport().set_keepalive(15)
            except BaseException:
                client.close()
                raise
            self.client = client

    def channel(self, peer):
        # No browser request performs authentication or retries a write request.
        transport = self.current_transport()
        if not transport or not transport.is_active():
            raise OSError('DEV connection is reconnecting.')
        return transport.open_channel('direct-tcpip', ('127.0.0.1', 8000), peer, timeout=10)

    def current_transport(self):
        with self.lock:
            return self.client.get_transport() if self.client else None

    def watch(self):
        previous = 'connected'
        while not self.stopped.wait(5):
            try:
                self.connect()
                state = 'connected'
            except (self.paramiko.AuthenticationException, self.paramiko.BadHostKeyException):
                print('SSH identity/authentication check failed; reopen after correcting local configuration.', flush=True)
                return
            except Exception:
                state = 'reconnecting'
            if state != previous:
                print('DEV transport: ' + state, flush=True)
                previous = state

    def close(self):
        self.stopped.set()
        if self.client:
            self.client.close()


class ForwardServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = False
    daemon_threads = True


class Forward(socketserver.BaseRequestHandler):
    def handle(self):
        channel = None
        try:
            channel = self.server.connection.channel(self.client_address)
            while True:
                ready, _, _ = select.select([self.request, channel], [], [], 75)
                if not ready:
                    break
                for source, target in [(self.request, channel), (channel, self.request)]:
                    if source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        target.sendall(data)
        except Exception:
            pass  # Gateway returns an unavailable response, without logging credentials.
        finally:
            if channel:
                channel.close()


def serve():
    from local_gateway import Gateway
    from local_terminal import Terminal
    paramiko, known, password, token = configuration()
    connection = Connection(paramiko, known, password)
    forward = gateway = None
    try:
        connection.connect()
        forward = ForwardServer(('127.0.0.1', 18080), Forward)
        forward.connection = connection
        gateway = Gateway(8000, 18080, token)
        gateway.terminal = Terminal(connection.current_transport)
        threading.Thread(target=forward.serve_forever, daemon=True).start()
        threading.Thread(target=connection.watch, daemon=True).start()
        print('Independent gateway ready: http://127.0.0.1:8000/', flush=True)
        gateway.serve_forever()
    finally:
        if gateway:
            gateway.server_close()
        if forward:
            forward.server_close()
        connection.close()


def ready():
    opener = build_opener(ProxyHandler({}))
    for path in ['/api/v1/health', '/api/v1/auth/status']:
        request = Request('http://127.0.0.1:8000' + path, headers={'X-NMS-Local-Auth': '1'})
        with opener.open(request, timeout=3) as response:
            if path.endswith('/auth/status') and response.headers.get('X-NMS-Local-Gateway') != '1':
                return False
            body = json.load(response)
            if body.get('status') != 'ok':
                return False
            data = body.get('data', {})
            if path.endswith('/health') and not (data.get('database') == 'ok' and data.get('live_enabled') is True):
                return False
            if path.endswith('/auth/status') and data.get('authenticated') is not True:
                return False
    return True


def start():
    configuration()
    # Refuse collisions before creating a child; do not reuse an unrelated service.
    with ExitStack() as sockets:
        for port in [8000, 18080]:
            probe = sockets.enter_context(socket.socket())
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(('127.0.0.1', port))
    STATE.mkdir(parents=True, exist_ok=True)
    log = STATE / 'gateway.log'
    # Do not let the caller's terminal or job own the long-lived gateway.
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB
    with log.open('ab', buffering=0) as output:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'serve'],
                                 stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                 creationflags=flags, close_fds=True, cwd=ROOT)
    try:
        deadline = time.monotonic() + 50
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise RuntimeError('Background gateway exited. See data/local-dashboard/gateway.log.')
            try:
                if ready():
                    (STATE / 'gateway.pid').write_text(str(child.pid), encoding='ascii')
                    print('Background gateway ready; PID ' + str(child.pid))
                    return
            except (OSError, ValueError):
                pass
            time.sleep(.5)
        raise RuntimeError('Gateway readiness check timed out. See data/local-dashboard/gateway.log.')
    except BaseException:
        # Only terminate the child created by this invocation.
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=10)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['check', 'start', 'serve'])
    parser.add_argument('--quiet', action='store_true')
    args = parser.parse_args()
    try:
        if args.command == 'check':
            configuration()
            if not args.quiet:
                print('Pinned direct SSH and encrypted local authorization are configured.')
        elif args.command == 'start':
            start()
        else:
            serve()
    except Exception as exc:
        # Tracebacks may include sensitive library context; report only the type.
        if not args.quiet:
            print('Local gateway could not start: ' + type(exc).__name__ + '. Check local configuration and port ownership.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
