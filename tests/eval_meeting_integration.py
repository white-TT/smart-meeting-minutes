"""在同一场本机 TCP 会议中验证失联、部分纪要确认与前端复制。"""

from base64 import b64decode
import json
from math import pi, sin
from pathlib import Path
import struct
import subprocess
from threading import Thread
import time

from eval_server import run
from eval_streaming_asr import FakeRecognizer
from eval_minutes import sample
from server import make_server


def tone(frequency):
    """生成 100 毫秒的 16 kHz 单声道小端 PCM 测试信号。"""
    samples = [int(4000 * sin(2 * pi * frequency * i / 16000)) for i in range(1600)]
    return struct.pack("<1600h", *samples)


def exercise(call, identity, provider_inputs):
    host = call("/api/meetings", post=True, body=identity("主持人"), expected=201)
    room = f"/api/meetings/{host['meeting_id']}/"
    guests = [call(room + "join", post=True, body=identity("同名成员")) for _ in range(2)]
    assert guests[0]["participant_id"] != guests[1]["participant_id"]
    guest, other_guest = guests
    events = []

    def request(path, user=host, post=True, body=None, expected=200):
        return call(room + path, token=user["token"], post=post, body=body, expected=expected)

    def wait_phase(phase):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            after = events[-1]["seq"] if events else 0
            batch = request(f"events?after={after}", post=False)["events"]
            events.extend(batch)
            if any(event["type"] == "meeting.state" and event["data"]["phase"] == phase for event in batch):
                return
        raise AssertionError(f"未收到会议状态 {phase}")

    request("leave", other_guest)
    request("resume", other_guest)
    request("leave", other_guest)
    roster = request("events", post=False)["events"][-1]["data"]["people"]
    assert len(roster) == 3 and sum(p["online"] for p in roster) == 2

    # 模拟收听端断网超过中继保留窗口，再用旧游标重连。
    expired, current = tone(440), tone(660)
    request("voice", guest, body=expired)
    time.sleep(0.68)
    request("voice", guest, body=current)
    packets = request("voice?after=0", post=False)["packets"]
    assert [b64decode(packet["pcm"]) for packet in packets] == [current]
    assert all(event["type"] == "meeting.roster" for event in request("events", post=False)["events"])

    request("start")
    for user, chunk in ((host, expired), (guest, current)):
        request("audio-open", user)
        request("audio?seq=1", user, body=chunk)
    request("audio-close")
    # 成员掉线时，不发送 audio-close，触发服务器真正的收尾超时。
    request("end")
    wait_phase("minutes_failed")
    assert not provider_inputs
    assert any(e["type"] == "transcript.warning" and e["data"]["code"] == "AUDIO_DRAIN_TIMEOUT"
               for e in events)
    assert any(e["type"] == "minutes.error" and e["data"]["code"] == "PARTIAL_TRANSCRIPT" for e in events)
    request("minutes-retry", guest, expected=403)
    request("minutes-retry")
    wait_phase("done")
    assert len(provider_inputs) == 1
    ready, = [e["data"] for e in events if e["type"] == "minutes.ready"]
    finals = [e["data"] for e in events if e["type"] == "transcript.final"]
    assert ready["partial_transcript"] is True
    assert ready["participants"] == ["主持人", "同名成员", "同名成员"]
    assert provider_inputs[0]["transcript"] == [
        {"segment_id": row["segment_id"], "text": row["text"]} for row in finals
    ]
    print("PASS: 同名重连、过期音频、失联收尾、主持人确认部分纪要", flush=True)
    return {"host": host, "events": events}


if __name__ == "__main__":
    attempts = []

    def provider(source):
        attempts.append(json.loads(source))
        return sample("01")

    with make_server("127.0.0.1", 0, FakeRecognizer, minutes_provider=provider) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            result = run(f"http://127.0.0.1:{server.server_port}",
                         scenario=lambda call, identity: exercise(call, identity, attempts))
        finally:
            server.shutdown()
            worker.join()
    subprocess.run(["node", str(Path(__file__).with_name("eval_frontend_recovery.mjs"))],
                   input=json.dumps(result), text=True, check=True)
