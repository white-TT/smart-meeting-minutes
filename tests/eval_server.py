"""启动隔离的服务，验证 HTTP 接口约定。"""

import argparse
from http.client import HTTPResponse
import io
import json
from pathlib import Path
import sys
from threading import Condition, Thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Handler, make_server


def run(base, in_process=False, scenario=None, recognizer_factory=None, minutes_provider=None):
    """在本机端口或进程内通道运行同一组 HTTP 断言。"""
    opener = build_opener(ProxyHandler({}))
    state = SimpleNamespace(meetings={}, creations={}, creation_lock=Condition(),
                            recognizer_factory=recognizer_factory, minutes_provider=minutes_provider)

    def call(path, *, post=False, body=None, token=None, expected=200, raw=False):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        if isinstance(body, dict):
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        elif body is not None:
            headers["Content-Type"] = "application/octet-stream"
        request = Request(base + path, data=body, headers=headers, method="POST" if post else "GET")
        if in_process:
            # 进程内测试也覆盖请求解析、状态码和响应序列化。
            metadata = [f"{request.method} {path} HTTP/1.0"]
            metadata.extend(f"{key}: {value}" for key, value in headers.items())
            metadata.extend([f"Content-Length: {len(body or b'')}", "", ""])
            incoming = io.BytesIO("\r\n".join(metadata).encode() + (body or b""))
            outgoing = io.BytesIO()
            connection = SimpleNamespace(makefile=lambda *_: incoming, sendall=outgoing.write)
            Handler(connection, ("127.0.0.1", 0), state)
            response = HTTPResponse(SimpleNamespace(makefile=lambda *_: io.BytesIO(outgoing.getvalue())))
            response.begin()
        else:
            try:
                response = opener.open(request, timeout=10)
            except HTTPError as error:
                response = error
        with response:
            payload = response.read()
            assert response.status == expected, (path, response.status, payload)
            return payload if raw else json.loads(payload)

    def identity(nickname):
        return {"nickname": nickname, "request_id": uuid4().hex}

    if scenario:
        return scenario(call, identity)
    assert b'/app.js' in call("/", raw=True)
    assert b"mergeSegment" in call("/app.js", raw=True)
    assert b"buildMinutesDocument" in call("/minutes-document.js", raw=True)
    host = call("/api/meetings", post=True, body=identity("小张"), expected=201)
    other = call("/api/meetings", post=True, body=identity("小王"), expected=201)
    assert host["meeting_id"] != other["meeting_id"]
    room = "/api/meetings/" + host["meeting_id"] + "/"
    token = host["token"]
    assert call(room + "join", post=True, body=identity(" "), expected=400)["error"]["code"] == "INVALID_FIELD"
    entry = identity("小陈")
    guest = call(room + "join", post=True, body=entry)
    assert call(room + "join", post=True, body=entry) == guest
    assert call(room + "events", token=other["token"], expected=401)["error"]["code"] == "INVALID_TOKEN"
    assert call(room + "start", post=True, token=guest["token"], expected=403)["error"]["code"] == "HOST_REQUIRED"
    initial = call(room + "events", token=token)["events"]
    assert all(e["type"] == "meeting.roster" for e in initial)
    assert len(initial[-1]["data"]["people"]) == 2
    call(room + "audio?seq=1", post=True, body=b"\x00\x00", token=token, expected=409)
    call(room + "start", post=True, token=token)
    call(room + "start", post=True, token=token)
    assert call(room + "audio?seq=2", post=True, body=b"\x00\x00", token=token, expected=409)["error"]["code"] == "AUDIO_SEQUENCE_GAP"
    call(room + "audio?seq=1", post=True, body=b"\x00", token=token, expected=400)
    assert not call(room + "audio?seq=1", post=True, body=b"\x00\x00", token=token)["duplicate"]
    assert call(room + "audio?seq=1", post=True, body=b"\x00\x00", token=token)["duplicate"]
    assert not call(room + "audio?seq=1", post=True, body=b"\x00\x00", token=guest["token"])["duplicate"]
    call(room + "leave", post=True, token=guest["token"])
    call(room + "end", post=True, token=token)
    call(room + "end", post=True, token=token)
    call(room + "join", post=True, body=identity("迟到成员"), expected=409)
    call(room + "audio?seq=2", post=True, body=b"\x00\x00", token=token, expected=409)
    events = initial[:]
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        events.extend(call(room + "events?after=" + str(events[-1]["seq"]), token=guest["token"])["events"])
        if events[-1]["type"] == "meeting.state" and events[-1]["data"]["phase"] == "done":
            break
    assert all(e["meeting_id"] == host["meeting_id"] for e in events)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert [e["data"]["phase"] for e in events if e["type"] == "meeting.state"] == [
        "recording", "closing", "generating", "done"
    ]
    drafts = [e["data"] for e in events if e["type"] == "transcript.partial"]
    assert [d["revision"] for d in drafts] == [1, 2, 3]
    assert {d["segment_id"] for d in drafts} == {"01"}
    finals = [e for e in events if e["type"] == "transcript.final"]
    assert [e["data"]["segment_id"] for e in finals] == ["01", "02", "03", "04"]
    completed, = [e for e in events if e["type"] == "transcript.completed"]
    result, = [e for e in events if e["type"] == "minutes.ready"]
    assert finals[-1]["seq"] < completed["seq"] < result["seq"]
    assert result["data"]["participants"] == ["小张", "小陈"]
    assert result["data"]["participant_count"] == 2
    assert result["data"]["actions"][-1]["evidence"] == ["04"]
    print("PASS: HTTP, roles, isolation, PCM, revisions, finalization and minutes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--in-process", action="store_true", help="Exercise the HTTP handler without a socket")
    if parser.parse_args().in_process:
        run("http://localhost", in_process=True)
    else:
        with make_server("127.0.0.1", 0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                run(f"http://127.0.0.1:{server.server_port}")
            finally:
                server.shutdown()
                thread.join()
