"""会议网页的本地服务，要求 Python 3.10 或更高版本。"""

import argparse
from base64 import b64encode
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
from threading import Condition, Thread
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from mock_events import advance
from minutes import MinutesError, MinutesProviderError, generate_minutes, openai_provider
from streaming_asr import FRAME_BYTES, StreamingAsr, vosk_factory


WEB = Path(__file__).resolve().parent / "web"
AUDIO_TYPE = "application/octet-stream"
LOGGER = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(self, status, code, message):
        self.status = status
        self.code = code
        super().__init__(message)


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def field(body, name, limit, required=True):
    value = body.get(name, "")
    if not isinstance(value, str) or len(value.strip()) > limit or (required and not value.strip()):
        raise ApiError(400, "INVALID_FIELD", f"{name} 格式无效")
    return value.strip()


class Meeting:
    """管理单个会议的状态与可回放的事件日志。

    请求处理器读写可变状态时须持有 `changed`。纪要任务在锁外调用模型，
    发布结果时再获取锁。
    """

    def __init__(self, topic, recognizer_factory=None, minutes_provider=None):
        self.id = uuid4().hex
        self.topic = topic
        self.phase = "waiting"
        self.people = {}
        self.requests = {}
        self.events = []
        self.changed = Condition()
        self.started_at = None
        self.ended_at = None
        self.timeline = []
        self.recognizer_factory = recognizer_factory
        self.streaming = None
        self.close_deadline = None
        self.minutes_provider = minutes_provider
        self.minutes_input = None
        self.voice_packets = deque(maxlen=128)
        self.voice_seq = 0

    def emit(self, event_type, **data):
        # 事件序号在本场会议内保持稳定，供客户端续读。
        self.events.append({"meeting_id": self.id, "seq": len(self.events) + 1,
                            "type": event_type, "data": data})
        self.changed.notify_all()

    def set_phase(self, phase):
        self.phase = phase
        if phase not in ("waiting", "recording"):
            self.voice_packets.clear()
        self.emit("meeting.state", phase=phase)

    def join(self, body, host=False):
        nickname = field(body, "nickname", 40)
        request_id = field(body, "request_id", 80)
        token = self.requests.get(request_id)
        if token:
            # 即使会议已结束，因应答丢失而重试的请求也应拿到原凭证。
            return self.credentials(token)
        if self.phase not in ("waiting", "recording"):
            raise ApiError(409, "MEETING_CLOSED", "会议已结束")
        token = uuid4().hex
        self.requests[request_id] = token
        self.people[token] = {"participant_id": uuid4().hex, "nickname": nickname,
                              "host": host, "online": True, "next_audio_seq": 1}
        self.roster_event()
        return self.credentials(token)

    def credentials(self, token):
        person = self.people[token]
        return {"meeting_id": self.id, "token": token, "host": person["host"],
                "participant_id": person["participant_id"], "topic": self.topic,
                "audio_mode": "vosk" if self.recognizer_factory else "mock"}

    def roster_event(self):
        self.emit("meeting.roster", people=[
            {key: value for key, value in person.items() if key != "next_audio_seq"}
            for person in self.people.values()
        ])

    def control(self, person, command):
        if command in ("start", "end", "minutes-retry") and not person["host"]:
            raise ApiError(403, "HOST_REQUIRED", "仅主持人可操作记录")
        if command == "minutes-retry":
            # 重复提交重试请求时，复用当前生成任务。
            if self.phase == "minutes_failed":
                self.start_minutes()
            elif self.phase not in ("generating", "done") or self.minutes_input is None:
                raise ApiError(409, "INVALID_STATE", "当前没有可重新生成的纪要")
        elif command == "start" and self.phase == "waiting":
            if self.recognizer_factory:
                try:
                    self.streaming = StreamingAsr(self.recognizer_factory(), self.emit)
                except Exception as error:
                    raise ApiError(503, "ASR_UNAVAILABLE", "无法启动语音识别") from error
            self.started_at = timestamp()
            self.set_phase("recording")
            if self.streaming:
                return {"phase": self.phase}
            now = time.monotonic()
            self.timeline = [(now + offset, step) for offset, step in
                             [(0.2, "draft1"), (0.55, "draft2"), (0.9, "draft3"), (1.25, "final1")]]
        elif command == "end" and self.phase == "recording":
            self.ended_at = timestamp()
            self.set_phase("closing")
            if self.streaming:
                self.close_deadline = time.monotonic() + 8
                self.advance_audio()
                return {"phase": self.phase}
            deadline = max(time.monotonic(), self.timeline[-1][0] if self.timeline else 0)
            self.timeline.extend([(deadline + 0.65, "tail"), (deadline + 1.3, "summary")])
        elif command in ("leave", "resume"):
            if command == "leave" and self.streaming and person["participant_id"] in self.streaming.sources:
                raise ApiError(409, "AUDIO_STILL_OPEN", "请先发送剩余音频并关闭麦克风")
            person["online"] = command == "resume"
            if command == "leave":
                source = person["participant_id"]
                self.voice_packets = deque((packet for packet in self.voice_packets if packet[2] != source),
                                           maxlen=self.voice_packets.maxlen)
            self.roster_event()
        elif not (command == "start" and self.phase == "recording" or
                  command == "end" and self.phase in ("closing", "generating", "minutes_failed", "done")):
            raise ApiError(409, "INVALID_STATE", "当前会议状态无法执行该操作")
        return {"phase": self.phase}

    def voice(self, person, raw):
        """短暂中继语音，录音开启前也可通话。"""
        if self.phase not in ("waiting", "recording") or not person["online"]:
            raise ApiError(409, "VOICE_CLOSED", "当前无法发送语音")
        if not 0 < len(raw) <= FRAME_BYTES or len(raw) % 2:
            raise ApiError(400, "INVALID_AUDIO", "语音包须为偶数字节且最多 3200 字节")
        self.voice_seq += 1
        self.voice_packets.append((self.voice_seq, time.monotonic(), person["participant_id"],
                                   b64encode(raw).decode("ascii")))
        self.changed.notify_all()
        return {"accepted": True}

    def read_voice(self, person, after):
        """续收新包，跳过本人的语音、积压的旧包和已离会的音源。"""
        deadline = time.monotonic() + 2
        if after is None:
            # 新收听者从实时位置加入，避免回放入会前的声音。
            after = self.voice_seq
        elif after > self.voice_seq:
            raise ApiError(400, "INVALID_CURSOR", "语音游标超出当前范围")
        while True:
            active = self.phase in ("waiting", "recording") and person["online"]
            now = time.monotonic()
            if not active:
                return {"after": self.voice_seq, "packets": [], "closed": True}
            online = {member["participant_id"] for member in self.people.values() if member["online"]}
            packets = [{"source": source, "pcm": pcm} for seq, received, source, pcm in self.voice_packets
                       if seq > after and now - received <= 0.6 and source in online
                       and source != person["participant_id"]]
            after = self.voice_seq
            if packets or now >= deadline:
                return {"after": after, "packets": packets, "closed": False}
            self.changed.wait(deadline - now)

    def read_events(self, after):
        """回放客户端游标之后的事件，无新事件时短暂等待。"""
        deadline = time.monotonic() + 8
        while True:
            now = time.monotonic()
            self.advance_audio()
            while self.timeline and self.timeline[0][0] <= now:
                _, step = self.timeline.pop(0)
                advance(self, step)
            if after > len(self.events):
                raise ApiError(400, "INVALID_CURSOR", "事件游标超出当前会议范围")
            if len(self.events) > after or now >= deadline:
                return {"events": self.events[after:]}
            wake = min(deadline, self.timeline[0][0]) if self.timeline else deadline
            if self.streaming and self.phase in ("recording", "closing"):
                # 没有新上传时，轮询也要检查混音帧是否到期。
                wake = min(wake, now + 0.1)
            self.changed.wait(max(0, wake - now))

    def advance_audio(self):
        """处理到期帧，待全部音源关闭或超时后定稿。"""
        if not self.streaming or self.phase not in ("recording", "closing"):
            return
        closing = self.phase == "closing"
        expired = closing and time.monotonic() >= self.close_deadline
        # 已登记的音源可能还有尾包留在浏览器队列中。
        finish = closing and (expired or not self.streaming.sources)
        if expired and self.streaming.sources:
            self.emit("transcript.warning", code="AUDIO_DRAIN_TIMEOUT",
                      message="部分参会端未及时发送完音频，以下为已收到的转写。")
            self.streaming.sources.clear()
        try:
            self.streaming.drain(final=finish)
        except Exception:
            self.streaming.sources.clear()
            if self.streaming.partial:
                self.emit("transcript.discarded", segment_id=f"{self.streaming.segment:02}")
            self.emit("transcript.warning", code="ASR_FAILED",
                      message="识别中断，已确认的转写仍可查看。")
            self.ended_at = self.ended_at or timestamp()
            self.prepare_minutes()
            return
        if finish:
            self.emit("transcript.completed", final_count=self.streaming.final_count)
            self.prepare_minutes()

    def prepare_minutes(self):
        """持有会议锁时固定转写和元信息，供生成与重试共用。"""
        segments = [
            {"segment_id": event["data"]["segment_id"], "text": event["data"]["text"]}
            for event in self.events if event["type"] == "transcript.final"
        ]
        if not segments or not self.minutes_provider:
            self.set_phase("done")
            return
        partial = any(event["type"] == "transcript.warning" for event in self.events)
        metadata = {"topic": self.topic, "started_at": self.started_at, "ended_at": self.ended_at,
                    "participants": [p["nickname"] for p in self.people.values()],
                    "partial_transcript": partial}
        self.minutes_input = (metadata, segments)
        if partial:
            # 由主持人确认现有的定稿片段是否足以生成纪要。
            self.emit("minutes.error", code="PARTIAL_TRANSCRIPT",
                      message="转写可能不完整。可用已确认的转写生成纪要。")
            self.set_phase("minutes_failed")
        else:
            self.start_minutes()

    def start_minutes(self):
        """释放锁前标记为生成中，防止并发请求重复发起生成。"""
        self.set_phase("generating")
        Thread(target=self.generate_in_background, args=self.minutes_input, daemon=True).start()

    def generate_in_background(self, metadata, segments):
        # 模型网络请求在锁外执行，以免阻塞事件轮询。
        try:
            result = generate_minutes(self.minutes_provider, metadata, segments)
        except Exception as error:
            if isinstance(error, MinutesProviderError):
                code, detail, status = error.code, str(error), error.status
            elif isinstance(error, MinutesError):
                code, detail, status = "MINUTES_INVALID", "模型输出未通过纪要结构或引用校验。", None
            else:
                code, detail, status = "MINUTES_FAILED", "纪要生成遇到异常。", None
            LOGGER.warning("Minutes failed meeting=%s code=%s upstream_status=%s exception=%s",
                           self.id, code, status, type(error).__name__)
            with self.changed:
                self.emit("minutes.error", code=code,
                          message=f"{detail} 转写已保留，主持人可以重试。")
                self.set_phase("minutes_failed")
            return
        with self.changed:
            # 先发布结果再切换终态，确保轮询端能收到纪要。
            self.emit("minutes.ready", **result)
            self.set_phase("done")

    def audio_control(self, person, action):
        if not self.streaming:
            raise ApiError(409, "INVALID_STATE", "真实音频采集尚未启动")
        source = person["participant_id"]
        if action == "audio-open":
            if self.phase != "recording" or not person["online"]:
                raise ApiError(409, "INVALID_STATE", "无法开启音频上传")
            self.streaming.open(source)
            self.changed.notify_all()
        else:
            if action == "audio-abort" and source in self.streaming.sources:
                self.emit("transcript.warning", code="AUDIO_UPLOAD_FAILED",
                          message="有参会端的部分音频未发送，以下为已收到的转写。")
            self.streaming.sources.pop(source, None)
            self.advance_audio()
        return {"next_audio_seq": person["next_audio_seq"]}

    def audio(self, person, seq, raw):
        """接收下一个 PCM 包，重试包只确认、不重复混音。"""
        if self.phase != "recording" and not (self.streaming and self.phase == "closing"):
            raise ApiError(409, "INVALID_STATE", "仅记录中接受音频")
        if not person["online"]:
            raise ApiError(409, "PARTICIPANT_OFFLINE", "重新入会后才能发送音频")
        if not 0 < len(raw) <= 32000 or len(raw) % 2:
            raise ApiError(400, "INVALID_AUDIO", "PCM 分片须为偶数字节且最多 32000 字节")
        if seq > person["next_audio_seq"]:
            raise ApiError(409, "AUDIO_SEQUENCE_GAP", "音频序号不连续")
        duplicate = seq < person["next_audio_seq"]
        if not duplicate:
            if self.streaming:
                source = person["participant_id"]
                if source not in self.streaming.sources:
                    raise ApiError(409, "AUDIO_NOT_OPEN", "该成员的音频上传未开启")
                if len(raw) > FRAME_BYTES:
                    raise ApiError(400, "INVALID_AUDIO", "真实音频分片最多 3200 字节")
                try:
                    self.streaming.push(source, raw)
                except ValueError as error:
                    raise ApiError(429, "AUDIO_TOO_FAST", "音频发送超过实时速度") from error
                self.changed.notify_all()
            person["next_audio_seq"] += 1
            self.advance_audio()
        return {"accepted": True, "duplicate": duplicate, "audio_seq": seq}


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # 通话按音频包发送请求，保留错误日志即可。
        if code == 200 and urlsplit(getattr(self, "path", "")).path.endswith("/voice"):
            return
        super().log_request(code, size)

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def send_data(self, status, data, content_type="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self):
        try:
            status, payload = self.route()
        except ApiError as error:
            status, payload = error.status, {"error": {"code": error.code, "message": str(error)}}
        except (BrokenPipeError, ConnectionResetError):
            return
        try:
            if payload is not None:
                self.send_data(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def read_body(self, expected_type):
        if self.headers.get_content_type() != expected_type:
            raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "请求内容类型不支持")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 <= length <= 32000:
            raise ApiError(400, "INVALID_LENGTH", "请求长度无效")
        return self.rfile.read(length)

    def json_body(self):
        try:
            value = json.loads(self.read_body("application/json"))
            if isinstance(value, dict):
                return value
        except (ValueError, UnicodeError):
            pass
        raise ApiError(400, "INVALID_JSON", "请求须为 JSON 对象")

    def route(self):
        url = urlsplit(self.path)
        path = url.path
        parts = path.strip("/").split("/")
        if self.command == "GET" and (path == "/" or path in (
            "/app.js", "/transcript.js", "/style.css", "/microphone.js", "/pcm-worklet.js",
            "/minutes-document.js", "/voice.js"
        )):
            filename, media = {
                "/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                "/transcript.js": ("transcript.js", "text/javascript"), "/style.css": ("style.css", "text/css"),
                "/microphone.js": ("microphone.js", "text/javascript"),
                "/pcm-worklet.js": ("pcm-worklet.js", "text/javascript"),
                "/minutes-document.js": ("minutes-document.js", "text/javascript"),
                "/voice.js": ("voice.js", "text/javascript")
            }[path]
            self.send_data(200, (WEB / filename).read_bytes(), media + "; charset=utf-8")
            return 200, None
        if self.command == "POST" and path == "/api/meetings":
            body = self.json_body()
            request_id = field(body, "request_id", 80)
            with self.server.creation_lock:
                if request_id in self.server.creations:
                    return 200, self.server.creations[request_id]
                meeting = Meeting(field(body, "topic", 100, required=False),
                                  getattr(self.server, "recognizer_factory", None),
                                  getattr(self.server, "minutes_provider", None))
                with meeting.changed:
                    result = meeting.join(body, host=True)
                self.server.meetings[meeting.id] = meeting
                self.server.creations[request_id] = result
                return 201, result
        if len(parts) != 4 or parts[:2] != ["api", "meetings"]:
            raise ApiError(404, "NOT_FOUND", "接口不存在")
        _, _, meeting_id, action = parts
        meeting = self.server.meetings.get(meeting_id)
        if not meeting:
            raise ApiError(404, "MEETING_NOT_FOUND", "会议不存在")
        if self.command == "POST" and action == "join":
            body = self.json_body()
            with meeting.changed:
                return 200, meeting.join(body)
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        audio = action in ("audio", "voice") and self.command == "POST"
        # 在会议锁外读取请求体，避免慢上传阻塞其他成员。
        raw = self.read_body(AUDIO_TYPE) if audio else None
        with meeting.changed:
            person = meeting.people.get(token)
            if not person:
                raise ApiError(401, "INVALID_TOKEN", "入会凭证无效")
            if self.command == "GET" and action == "events":
                return 200, meeting.read_events(self.number(url.query, "after", 0))
            if self.command == "GET" and action == "voice":
                after = self.number(url.query, "after", 0) if "after" in parse_qs(url.query) else None
                return 200, meeting.read_voice(person, after)
            if self.command == "POST" and action in ("start", "end", "leave", "resume", "minutes-retry"):
                return 200, meeting.control(person, action)
            if self.command == "POST" and action in ("audio-open", "audio-close", "audio-abort"):
                return 200, meeting.audio_control(person, action)
            if audio:
                if action == "voice":
                    return 200, meeting.voice(person, raw)
                return 200, meeting.audio(person, self.number(url.query, "seq", 1, required=True), raw)
        raise ApiError(404, "NOT_FOUND", "接口不存在")

    @staticmethod
    def number(query, key, minimum, required=False):
        try:
            raw = parse_qs(query).get(key, ["" if required else str(minimum)])
            value = int(raw[0])
            if value >= minimum:
                return value
        except ValueError:
            pass
        raise ApiError(400, "INVALID_NUMBER", f"{key} 格式无效")


def make_server(host, port, recognizer_factory=None, minutes_provider=None):
    server = ThreadingHTTPServer((host, port), Handler)
    server.meetings = {}
    server.creations = {}
    server.creation_lock = Condition()
    server.recognizer_factory = recognizer_factory
    server.minutes_provider = minutes_provider
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--vosk-model", type=Path, help="Path to an extracted Vosk model")
    parser.add_argument("--minutes-model", help="OpenAI or DeepSeek model supporting structured output")
    args = parser.parse_args()
    factory = vosk_factory(args.vosk_model) if args.vosk_model else None
    try:
        provider = openai_provider(args.minutes_model)
    except MinutesError as error:
        parser.error(str(error))
    with make_server(args.host, args.port, factory, provider) as server:
        print(f"http://{args.host}:{server.server_port}", flush=True)
        server.serve_forever()
