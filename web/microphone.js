const deniedMessage = "麦克风权限被拒绝。请在地址栏的站点设置中允许麦克风后重试。若已允许，请检查 Windows 麦克风隐私权限。";

function microphoneError(error) {
  // 同一个权限异常可能来自站点设置或系统限制，提示保留两种排查路径。
  switch (error.name) {
    case "NotAllowedError":
    case "PermissionDeniedError":
      return new Error(deniedMessage, { cause: error });
    case "NotFoundError":
      return new Error("未找到麦克风，请连接设备并确认系统已启用输入设备。", { cause: error });
    case "NotReadableError":
    case "AbortError":
      return new Error("无法读取麦克风，请检查设备是否被其他应用占用，或更换输入设备。", { cause: error });
    default:
      return error;
  }
}

/** 打开本地音频设备，登记音源后由 AudioUpload 启用 PCM 输出。 */
export async function openMicrophone() {
  if (globalThis.isSecureContext === false) {
    throw new Error("当前地址不支持麦克风。单机测试请用 http://127.0.0.1:8000，其他设备请用同一个可信 HTTPS 地址。");
  }
  const policy = document.permissionsPolicy ?? document.featurePolicy;
  if (policy?.allowsFeature?.("microphone") === false) {
    throw new Error("当前页面环境禁用了麦克风。请在 Chrome 或 Edge 的普通标签页直接打开入会链接后重试。");
  }
  if (!navigator.mediaDevices?.getUserMedia || !globalThis.AudioWorkletNode) {
    throw new Error("当前浏览器环境不支持音频采集，请在最新版 Chrome 或 Edge 中直接打开入会链接。");
  }
  const context = new AudioContext({ sampleRate: 48000 });
  let stream;
  try {
    const ready = context.resume();
    // 权限弹窗仍开启时也要接住音频上下文恢复失败。
    void ready.catch(() => {});
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
        video: false,
      });
    } catch (error) {
      throw microphoneError(error);
    }
    await ready;
    await context.audioWorklet.addModule("/pcm-worklet.js");
    const source = context.createMediaStreamSource(stream);
    function createCaptureNode() {
      const node = new AudioWorkletNode(context, "pcm-capture", {
        numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1, channelCountMode: "explicit",
      });
      // 处理器输出静音，连接到输出端是为了持续驱动处理。
      source.connect(node).connect(context.destination);
      return node;
    }
    // 两个处理器共享物理麦克风。通话和转写分别控制采集起点与结束。
    return { context, stream, source, createCaptureNode, node: createCaptureNode() };
  } catch (error) {
    stream?.getTracks().forEach((track) => track.stop());
    void context.close();
    throw error;
  }
}

/** 逐包上传 PCM，收到当前包的确认后再发下一个。 */
export class AudioUpload {
  constructor(api, path, device, onError) {
    this.api = api;
    this.path = path;
    this.device = device;
    this.onError = onError;
    this.queue = Promise.resolve();
    this.pending = 0;
  }

  async start() {
    const { next_audio_seq } = await this.api(this.path("audio-open"), { method: "POST" });
    this.seq = next_audio_seq;
    this.device.node.port.onmessage = ({ data }) => this.receive(data);
    this.device.node.port.postMessage("start");
  }

  receive(data) {
    if (data === "flushed") {
      this.flushed?.();
      return;
    }
    if (this.error) return;
    if (this.pending >= 30) {
      // 上传跟不上采集时限制队列长度，控制积压时长。
      this.fail(new Error("音频上传积压，部分音频未发送"));
      return;
    }
    this.pending++;
    this.queue = this.queue.then(async () => {
      if (this.error) return;
      // 首次应答丢失时沿用同一序号重传。
      const path = this.path("audio?seq=" + this.seq);
      for (let retry = 0; ; retry++) {
        try {
          await this.api(path, { method: "POST", body: data, signal: AbortSignal.timeout(2000) });
          this.seq++;
          break;
        } catch (error) {
          if (retry || (error.status && error.status !== 429)) throw error;
          await new Promise((resolve) => setTimeout(resolve, 150));
        }
      }
    }).catch((error) => this.fail(error)).finally(() => this.pending--);
  }

  fail(error) {
    if (this.error) return;
    this.error = error;
    this.onError(error);
  }

  async stop() {
    const port = this.device.node.port;
    let timeout;
    await new Promise((resolve) => {
      this.flushed = resolve;
      timeout = setTimeout(() => {
        this.fail(new Error("未收到麦克风收尾确认"));
        resolve();
      }, 1000);
      port.postMessage("flush");
    });
    clearTimeout(timeout);
    port.onmessage = null;
    // 音频处理器先给出短尾包，再确认已冲刷。
    // 等尾包上传完成后再通知服务器关闭音源。
    await this.queue;
    const command = this.error ? "audio-abort" : "audio-close";
    await this.api(this.path(command), { method: "POST", signal: AbortSignal.timeout(3000) });
  }
}
