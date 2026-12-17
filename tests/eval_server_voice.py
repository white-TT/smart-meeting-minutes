"""通过真实本机 HTTP 验证双向语音中继和录音边界。"""

from base64 import b64decode
from threading import Thread

from eval_server import run
from eval_streaming_asr import FakeRecognizer
from eval_minutes import sample
from server import make_server


def scenario(call, identity):
    host = call("/api/meetings", post=True, body=identity("主持人"), expected=201)
    other = call("/api/meetings", post=True, body=identity("其他会议"), expected=201)
    room = "/api/meetings/" + host["meeting_id"] + "/"
    guest = call(room + "join", post=True, body=identity("成员"))

    def voice(action, actor, *, body=None, status=200):
        return call(room + action, post=body is not None, body=body, token=actor["token"], expected=status)

    first = b"\x01\x00" * 1600
    second = b"\x02\x00" * 1600
    voice("voice", host, body=b"\x01", status=400)
    voice("voice", other, body=first, status=401)
    call(room + "audio?seq=1", post=True, body=first, token=host["token"], expected=409)
    assert voice("voice", host, body=first)["accepted"]
    assert voice("voice", guest, body=second)["accepted"]

    for actor, sender, data in [(host, guest, second), (guest, host, first)]:
        received = voice("voice?after=0", actor)
        packet, = received["packets"]
        assert packet["source"] == sender["participant_id"]
        assert b64decode(packet["pcm"]) == data
        assert received["after"] == 2
    assert voice("voice", guest)["packets"] == []
    events = call(room + "events", token=host["token"])["events"]
    assert all(event["type"] == "meeting.roster" for event in events)

    call(room + "start", post=True, token=host["token"])
    call(room + "audio-open", post=True, token=host["token"])
    call(room + "audio?seq=1", post=True, token=host["token"], body=first)
    voice("voice", guest, body=second)
    assert len(voice("voice?after=2", host)["packets"]) == 1
    voice("voice", guest, body=second)
    call(room + "leave", post=True, token=guest["token"])
    voice("voice", guest, body=second, status=409)
    assert voice("voice?after=3", host)["packets"] == []
    assert voice("voice?after=0", guest)["closed"]
    call(room + "end", post=True, token=host["token"])
    assert voice("voice?after=0", host)["closed"]
    voice("voice", host, body=first, status=409)
    # 停止通话后，转写仍可收尾，最后的定稿才进入纪要。
    call(room + "audio?seq=2", post=True, token=host["token"], body=b"\x03\x00")
    call(room + "audio-close", post=True, token=host["token"])
    events = call(room + "events", token=host["token"])["events"]
    if events[-1]["data"].get("phase") != "done":
        cursor = events[-1]["seq"]
        events.extend(call(room + f"events?after={cursor}", token=host["token"])["events"])
    types = [event["type"] for event in events]
    assert types.index("transcript.completed") < types.index("minutes.ready")
    print("PASS: 双向语音、房间隔离、本人排除、离会、转写尾包和纪要")


if __name__ == "__main__":
    with make_server("127.0.0.1", 0, FakeRecognizer, minutes_provider=lambda _: sample("01")) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            run(f"http://127.0.0.1:{server.server_port}", scenario=scenario)
        finally:
            server.shutdown()
            worker.join()
