"""Use the existing API's validation and queries, without a network loopback hop."""
from __future__ import annotations

import asyncio
import json

from fastapi import Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.modules import assistant
from app.modules.assistant_provider import ProviderError


async def _read(app, path):
    route, _, query = path.partition("?")
    if not assistant.permitted_read(route):
        raise ValueError("unsupported read")
    parts = bytearray()
    status = None
    sent = False
    finished = asyncio.Event()

    async def receive():
        nonlocal sent
        if sent:
            await finished.wait()
            return {"type":"http.disconnect"}
        sent = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            parts.extend(message["body"])
            if not message.get("more_body", False):
                finished.set()

    # Dispatch only GETs to our own API, without cookies or admin credentials.
    await app({"type":"http", "asgi":{"version":"3.0","spec_version":"2.4"},
               "method":"GET", "scheme":"http", "http_version":"1.1",
               "path":"/api/v1" + route, "root_path":"",
               "query_string":query.encode("ascii"), "headers":[]}, receive, send)
    if status != 200:
        raise ValueError("evidence unavailable")
    return json.loads(parts)["data"]


async def _frames(stream, ready):
    try:
        while True:
            try:
                await asyncio.wait_for(ready.wait(), assistant.HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                yield assistant.HEARTBEAT
                continue
            ready.clear()
            payload, finished = stream.take()
            if payload:
                yield payload
            if finished:
                return
    finally:
        stream.close()


def register_assistant(app, require_admin, reply):
    @app.post("/api/v1/assistant/status", dependencies=[Depends(require_admin)])
    @app.post("/api/v1/assistant/test", dependencies=[Depends(require_admin)])
    @app.post("/api/v1/assistant/ask", dependencies=[Depends(require_admin)])
    async def ask(request: Request):
        operation = request.scope["path"].rsplit("/", 1)[-1]
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise HTTPException(415,"请使用 JSON 请求。")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > assistant.MAX_BODY:
                raise HTTPException(413,"对话内容过长，请缩短后重试。")
            raw.extend(chunk)
        loop = asyncio.get_running_loop()

        def read(path):
            future = asyncio.run_coroutine_threadsafe(_read(app,path), loop)
            return future.result(timeout=65 if path.startswith(("/analysis?", "/traffic/matrix?")) else 20)

        try:
            stream = None
            if assistant.wants_stream(operation, request.headers.get("accept", "")):
                ready = asyncio.Event()
                stream = assistant.AssistantStream(lambda: loop.call_soon_threadsafe(ready.set))
            task = assistant.submit(operation, bytes(raw), read,
                                    admin_token=request.headers.get("x-admin-token", ""), stream=stream)
            if stream is not None:
                # Keep each event visible immediately even when the browser accepts gzip.
                return StreamingResponse(_frames(stream, ready), media_type=assistant.STREAM_TYPE,
                                         headers={"Cache-Control": "no-store, no-transform",
                                                  "Content-Encoding": "identity",
                                                  "X-Accel-Buffering": "no", "Vary": "Accept"})
            return reply(await asyncio.wrap_future(task), data_source="none")
        except ProviderError as error:
            raise HTTPException(error.status,str(error)) from None
        except Exception:
            # Never include a request, token, provider URL or upstream exception.
            raise HTTPException(502,"助手暂时无法完成请求，请检查连接和监测数据。") from None
