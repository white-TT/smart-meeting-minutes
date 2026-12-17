class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.recording = false;
    // 16 kHz 单声道的 100 毫秒音频，每个采样占两个字节。
    this.frame = new ArrayBuffer(3200);
    this.pcm = new DataView(this.frame);
    this.used = 0;
    this.sum = 0;
    this.count = 0;
    this.position = 0;
    this.port.onmessage = ({ data }) => {
      if (data === "start") this.recording = true;
      if (data === "flush") {
        this.recording = false;
        this.send();
        this.position = this.sum = this.count = 0;
        this.port.postMessage("flushed");
      }
    };
  }

  send() {
    if (!this.used) return;
    const bytes = this.frame.slice(0, this.used);
    this.port.postMessage(bytes, [bytes]);
    this.used = 0;
  }

  process(inputs) {
    const mono = inputs[0]?.[0];
    if (!this.recording || !mono) return true;
    for (const value of mono) {
      // 跨处理块保留降采样相位，兼容 44.1 kHz 等采样率。
      // 对每个输出采样对应的输入样本求平均。
      this.sum += value;
      this.count++;
      this.position += 16000;
      if (this.position < sampleRate) continue;
      this.position -= sampleRate;
      const sample = Math.max(-1, Math.min(1, this.sum / this.count));
      this.pcm.setInt16(this.used, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
      this.used += 2;
      this.sum = this.count = 0;
      if (this.used === this.frame.byteLength) this.send();
    }
    return true;
  }
}

registerProcessor("pcm-capture", PcmCapture);
