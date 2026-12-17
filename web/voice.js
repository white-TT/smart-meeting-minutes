const sampleRate = 16000;

/** 通话允许丢弃过期包，采集队列不等待网络重试。 */
export function sendVoice(api, path, device, onError) {
  const node = device.createCaptureNode();
  let pending = false;
  let stopped = false;
  node.port.onmessage = async ({ data }) => {
    if (pending || stopped) return;
    pending = true;
    try {
      await api(path("voice"), { method: "POST", body: data, signal: AbortSignal.timeout(900) });
    } catch (error) {
      if (!stopped && error.status !== 409) onError(error);
    } finally {
      pending = false;
    }
  };
  node.port.postMessage("start");
  return () => {
    stopped = true;
    node.port.onmessage = null;
    node.port.postMessage("flush");
    device.source.disconnect(node);
    node.disconnect();
  };
}

export class VoicePlayer {
  constructor(api, path, onStatus) {
    this.api = api;
    this.path = path;
    this.onStatus = onStatus;
    this.context = new AudioContext();
    this.output = this.context.createDynamicsCompressor();
    this.output.connect(this.context.destination);
    this.ends = new Map();
    this.abort = new AbortController();
  }

  async start() {
    await this.context.resume();
    if (this.abort.signal.aborted) return;
    this.onStatus("正在收听会议语音");
    void this.poll();
  }

  async poll() {
    let cursor;
    while (!this.abort.signal.aborted) {
      try {
        const action = cursor === undefined ? "voice" : "voice?after=" + cursor;
        const signal = AbortSignal.any([this.abort.signal, AbortSignal.timeout(5000)]);
        const result = await this.api(this.path(action), { signal });
        if (this.abort.signal.aborted || result.closed) return;
        cursor = result.after;
        for (const packet of result.packets) this.play(packet);
        this.onStatus("正在收听会议语音");
      } catch (error) {
        if (this.abort.signal.aborted) return;
        if (error.status >= 400 && error.status < 500) {
          this.onStatus("收听已中断，请重新加入会议");
          return;
        }
        this.onStatus("语音收听暂时中断，正在重连");
        await new Promise((resolve) => setTimeout(resolve, 350));
      }
    }
  }

  play({ source, pcm }) {
    const bytes = Uint8Array.from(atob(pcm), (byte) => byte.charCodeAt(0));
    const input = new DataView(bytes.buffer);
    const buffer = this.context.createBuffer(1, bytes.length / 2, sampleRate);
    const output = buffer.getChannelData(0);
    for (let index = 0; index < output.length; index++) {
      output[index] = input.getInt16(index * 2, true) / 32768;
    }
    const now = this.context.currentTime;
    const end = this.ends.get(source) ?? 0;
    // 每路独立排队可保留重叠发言，过期音频不延长播放延迟。
    if (end > now + 0.35) return;
    const start = end > now ? end : now + 0.06;
    const node = this.context.createBufferSource();
    node.buffer = buffer;
    node.connect(this.output);
    node.start(start);
    this.ends.set(source, start + buffer.duration);
  }

  stop() {
    this.abort.abort();
    void this.context.close();
  }
}
