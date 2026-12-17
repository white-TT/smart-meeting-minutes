"""测试流式转写协议，也可用真实的 16 kHz WAV 验证 Vosk。"""

import argparse
import json
from pathlib import Path
import struct
from threading import Thread
import time
import unittest
import wave

from eval_server import run
from server import Meeting, make_server
from streaming_asr import FRAME_BYTES, StreamingAsr, vosk_factory


class FakeRecognizer:
    def __init__(self):
        self.frames = []

    def AcceptWaveform(self, pcm):
        self.frames.append(pcm)
        return False

    def PartialResult(self):
        return json.dumps({"partial": f"修订{len(self.frames)}"})

    def FinalResult(self):
        return json.dumps({"text": "尾句已收到" if self.frames else ""})


class StreamingTests(unittest.TestCase):
    def test_mix_and_finalize(self):
        now = [0]
        events = []
        rec = FakeRecognizer()
        engine = StreamingAsr(rec, lambda event, **data: events.append((event, data)), lambda: now[0])
        for name in ("host", "guest"):
            engine.open(name)
            engine.push(name, struct.pack("<h", 20000))
        engine.drain()
        self.assertFalse(rec.frames)
        now[0] = 1
        engine.drain()
        self.assertEqual(len(rec.frames), 1)
        self.assertEqual(len(rec.frames[0]), FRAME_BYTES)
        self.assertEqual(struct.unpack_from("<h", rec.frames[0])[0], 32767)
        engine.drain(final=True)
        self.assertEqual([item[0] for item in events], ["transcript.partial", "transcript.final"])
        self.assertEqual([item[1]["revision"] for item in events], [1, 2])
        self.assertEqual({item[1]["segment_id"] for item in events}, {"01"})

    def test_silent_timeout_marks_incomplete(self):
        meeting = Meeting("", FakeRecognizer)
        host = {"host": True, "online": True, "participant_id": "host", "next_audio_seq": 1}
        with meeting.changed:
            meeting.control(host, "start")
            meeting.audio_control(host, "audio-open")
            meeting.control(host, "end")
            meeting.close_deadline = 0
            meeting.advance_audio()
        self.assertEqual(meeting.phase, "done")
        warning = next(e for e in meeting.events if e["type"] == "transcript.warning")
        self.assertEqual(warning["data"]["code"], "AUDIO_DRAIN_TIMEOUT")
        self.assertFalse(any(e["type"] == "transcript.final" for e in meeting.events))

    def test_no_microphone_finishes_cleanly(self):
        meeting = Meeting("", FakeRecognizer)
        with meeting.changed:
            meeting.control({"host": True}, "start")
            meeting.control({"host": True}, "end")
        completed, = [e for e in meeting.events if e["type"] == "transcript.completed"]
        self.assertEqual(completed["data"]["final_count"], 0)
        self.assertEqual(meeting.phase, "done")

    def test_failed_recognizer_keeps_previous_final(self):
        class FailingRecognizer(FakeRecognizer):
            def FinalResult(self):
                raise RuntimeError("model failure")

        meeting = Meeting("", FailingRecognizer)
        with meeting.changed:
            meeting.control({"host": True}, "start")
            meeting.streaming.result("前一句已确认", final=True)
            meeting.streaming.result("尚未确认", final=False)
            meeting.control({"host": True}, "end")
        types = [event["type"] for event in meeting.events]
        self.assertIn("transcript.final", types)
        self.assertIn("transcript.discarded", types)
        self.assertIn("transcript.warning", types)
        self.assertNotIn("transcript.completed", types)


def scenario(call, identity, wav=None, minutes=False, topic="", participants=("主持人", "线上成员")):
    host = call("/api/meetings", post=True, body={**identity(participants[0]), "topic": topic}, expected=201)
    assert host["audio_mode"] == "vosk"
    room = "/api/meetings/" + host["meeting_id"] + "/"
    guests = [call(room + "join", post=True, body=identity(name)) for name in participants[1:]]
    guest = guests[0] if guests else None

    def request(action, who=host, status=200, body=None, post=True):
        return call(room + action, post=post, token=who["token"], expected=status, body=body)

    request("audio-open", status=409)
    if guest:
        request("start", guest, status=403)
    request("start")
    request("audio?seq=1", body=b"\x00\x00", status=409)
    request("audio-open")
    assert request("audio-open")["next_audio_seq"] == 1
    request("audio?seq=1", body=b"\x00" * (FRAME_BYTES + 2), status=400)
    if wav:
        with wave.open(str(wav), "rb") as audio:
            assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 16000)
            frame = audio.readframes(1600)
            seq = 1
            start = time.monotonic()
            while frame:
                following = audio.readframes(1600)
                if not following:
                    # 在收尾状态发送末包，验证服务会等尾包再定稿。
                    request("end")
                request(f"audio?seq={seq}", body=frame)
                seq += 1
                frame = following
                time.sleep(max(0, start + (seq - 1) * 0.1 - time.monotonic()))
            assert seq > 1, "WAV contains no samples"
    else:
        request("audio-open", guest)
        request("audio?seq=1", body=b"\x00" * FRAME_BYTES)
        assert request("audio?seq=1", body=b"\x00" * FRAME_BYTES)["duplicate"]
        request("audio?seq=3", body=b"\x00\x00", status=409)
        assert request("end")["phase"] == "closing"
        request("audio?seq=1", guest, body=b"\x01\x00")
        request("audio-close", guest)
        assert request("end")["phase"] == "closing"
        request("audio?seq=2", body=b"\x02\x00")
    request("audio-close")
    request("audio-close")
    request("audio?seq=99", body=b"\x00\x00", status=409)
    events = request("events", post=False)["events"]
    if minutes:
        deadline = time.monotonic() + 65
        while events[-1]["data"].get("phase") not in ("done", "minutes_failed") and time.monotonic() < deadline:
            after = events[-1]["seq"]
            events.extend(request(f"events?after={after}", post=False)["events"])
        result = next((event["data"] for event in events if event["type"] == "minutes.ready"), None)
        if any(event["type"] in ("minutes.error", "transcript.warning") for event in events):
            raise RuntimeError("ASR 或纪要生成未完成，请检查服务配置后重试")
        segments = [event["data"] for event in events if event["type"] == "transcript.final"]
        if segments and result is None:
            raise RuntimeError("未收到结构化纪要")
        return segments, result
    finals = [event for event in events if event["type"] == "transcript.final"]
    completed, = [event for event in events if event["type"] == "transcript.completed"]
    assert finals and finals[-1]["seq"] < completed["seq"], "没有生成最终转写"
    assert not any(e["type"] == "transcript.warning" for e in events)
    assert events[-1]["data"]["phase"] == "done"
    if wav:
        print("识别结果 " + " ".join(event["data"]["text"] for event in finals))
    print("PASS: streaming HTTP, PCM boundaries, drain and final result")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path)
    parser.add_argument("--wav", type=Path)
    parser.add_argument("--tcp", action="store_true")
    args = parser.parse_args()
    if bool(args.model) != bool(args.wav):
        parser.error("--model and --wav must be supplied together")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(StreamingTests)
    if not unittest.TextTestRunner().run(suite).wasSuccessful():
        raise SystemExit(1)
    factory = vosk_factory(args.model) if args.model else FakeRecognizer
    execute = lambda call, identity: scenario(call, identity, args.wav)
    if args.tcp:
        with make_server("127.0.0.1", 0, factory) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                run(f"http://127.0.0.1:{server.server_port}", scenario=execute)
            finally:
                server.shutdown()
                worker.join()
    else:
        run("http://localhost", in_process=True, scenario=execute, recognizer_factory=factory)
