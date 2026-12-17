"""单场会议的 16 kHz PCM 收集、混音和 Vosk 识别。"""

from array import array
import json
import sys
import time


FRAME_SAMPLES = 1600
FRAME_BYTES = FRAME_SAMPLES * 2
FRAME_SECONDS = 0.1


class StreamingAsr:
    """在共同时间线上混合各音源的 PCM 帧并发布转写修订。"""

    def __init__(self, recognizer, emit, clock=time.monotonic):
        self.recognizer = recognizer
        self.emit = emit
        self.clock = clock
        self.started = clock()
        # 每个音源保存下一帧编号，None 表示尚未收到首包。
        self.sources = {}
        self.frames = {}
        self.next_frame = 0
        self.segment = 1
        self.revision = 0
        self.partial = ""
        self.final_count = 0

    def open(self, source):
        self.sources.setdefault(source, None)

    def push(self, source, pcm):
        samples = array("h")
        samples.frombytes(pcm)
        if sys.byteorder != "little":
            samples.byteswap()
        current = int((self.clock() - self.started) / FRAME_SECONDS)
        frame = self.sources[source]
        if frame is None:
            # 用到达时间减去一个音频包的时长，粗略估算采集时间。
            frame = max(self.next_frame, current - 1)
        if frame > current + 20:
            raise ValueError("audio sent too far ahead of real time")
        # 原时隙已处理时，让迟到的音源从当前时间线继续。
        frame = max(frame, self.next_frame)
        mixed = self.frames.setdefault(frame, [0] * FRAME_SAMPLES)
        # 先用较宽的数值范围叠加，编码为 PCM 时再统一限幅。
        for index, sample in enumerate(samples):
            mixed[index] += sample
        self.sources[source] = frame + 1

    def drain(self, final=False):
        # 保留短暂的抖动缓冲，让来自不同设备的近同时音频可以对齐。
        before = int((self.clock() - self.started) / FRAME_SECONDS) - 5
        ready = sorted(frame for frame in self.frames if final or frame < before)
        for frame in ready:
            # 最多补一秒静音，保留静音切换之间的停顿。
            gap = min(frame - self.next_frame, 10)
            if gap:
                self.feed(bytes(gap * FRAME_BYTES))
            pcm = array("h", (max(-32768, min(32767, v)) for v in self.frames.pop(frame)))
            if sys.byteorder != "little":
                pcm.byteswap()
            self.feed(pcm.tobytes())
            self.next_frame = frame + 1
        if final:
            self.result(json.loads(self.recognizer.FinalResult())["text"], final=True)

    def feed(self, pcm):
        if self.recognizer.AcceptWaveform(pcm):
            self.result(json.loads(self.recognizer.Result())["text"], final=True)
        else:
            self.result(json.loads(self.recognizer.PartialResult())["partial"], final=False)

    def result(self, text, final):
        """临时片段定稿或撤销后才推进片段编号。"""
        text = text.strip()
        segment_id = f"{self.segment:02}"
        if text and (final or text != self.partial):
            self.revision += 1
            self.emit("transcript.final" if final else "transcript.partial",
                      segment_id=segment_id, revision=self.revision, text=text)
        if final:
            if not text and self.partial:
                self.emit("transcript.discarded", segment_id=segment_id)
            if text or self.partial:
                self.segment += 1
            self.final_count += bool(text)
            self.partial = ""
            self.revision = 0
        elif text:
            self.partial = text


def vosk_factory(path):
    """复用已加载的模型，每场会议使用独立的识别器。"""
    from vosk import KaldiRecognizer, Model

    model = Model(str(path))
    return lambda: KaldiRecognizer(model, 16000)
