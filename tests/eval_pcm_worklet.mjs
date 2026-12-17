import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";

const code = await readFile(new URL("../web/pcm-worklet.js", import.meta.url), "utf8");
for (const rate of [44100, 48000]) {
  let Worklet;
  const messages = [];
  vm.runInNewContext(code, {
    sampleRate: rate,
    AudioWorkletProcessor: class {
      port = { postMessage: (message) => messages.push(message) };
    },
    registerProcessor: (_, constructor) => { Worklet = constructor; },
  });
  const worklet = new Worklet();
  const feed = (length, value) => {
    for (let offset = 0; offset < length; offset += 128) {
      const samples = new Float32Array(Math.min(128, length - offset)).fill(value);
      worklet.process([[samples]]);
    }
  };
  const send = (data) => worklet.port.onmessage({ data });
  feed(rate, 1);
  assert.equal(messages.length, 0);
  send("start");
  feed(rate / 10, 1);
  assert.equal(messages[0].byteLength, 3200);
  assert.equal(new DataView(messages[0]).getInt16(0, true), 32767);
  feed(rate / 100, -1);
  send("flush");
  assert.equal(messages[1].byteLength, 320);
  assert.equal(new DataView(messages[1]).getInt16(0, true), -32768);
  assert.equal(messages[2], "flushed");
  feed(rate, 0);
  assert.equal(messages.length, 3);
  send("start");
  send("flush");
  assert.equal(messages[3], "flushed");
}
console.log("PASS: disabled capture, 44.1/48 kHz conversion, PCM endian, tail and mute");

const uploadCode = await readFile(new URL("../web/microphone.js", import.meta.url), "utf8");
const { AudioUpload, openMicrophone } = await import("data:text/javascript," + encodeURIComponent(uploadCode));
const calls = [];
const port = {
  postMessage(command) {
    if (command === "flush") {
      this.onmessage({ data: new ArrayBuffer(2) });
      this.onmessage({ data: "flushed" });
    }
  },
};
const api = async (path) => {
  calls.push(path);
  if (path === "audio-open") return { next_audio_seq: 6 };
  if (path === "audio?seq=6" && calls.length === 2) throw new TypeError("offline");
};
const uploader = new AudioUpload(api, (path) => path, { node: { port } }, assert.fail);
await uploader.start();
port.onmessage({ data: new ArrayBuffer(3200) });
await uploader.stop();
assert.deepEqual(calls, ["audio-open", "audio?seq=6", "audio?seq=6", "audio?seq=7", "audio-close"]);
console.log("PASS: upload retry, tail ordering and audio-close");

// 模拟浏览器的权限边界，验证页面提示以及申请失败后的资源释放。
let audioClosed = 0;
let mediaRequests = 0;
let permissionGranted = false;
let trackStopped = false;
const mediaStream = { getTracks: () => [{ stop() { trackStopped = true; } }] };
Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: {
    mediaDevices: {
      async getUserMedia(options) {
        mediaRequests++;
        assert.equal(options.video, false);
        if (!permissionGranted) throw new DOMException("Permission denied", "NotAllowedError");
        return mediaStream;
      },
    },
  },
});
globalThis.document = { featurePolicy: { allowsFeature: () => false } };
globalThis.AudioWorkletNode = class { connect() {} };
globalThis.AudioContext = class {
  audioWorklet = { addModule: async () => {} };
  async resume() {}
  async close() { audioClosed++; }
  createMediaStreamSource() { return { connect: (node) => node }; }
};
globalThis.isSecureContext = false;
await assert.rejects(openMicrophone, /可信 HTTPS/);
globalThis.isSecureContext = true;
await assert.rejects(openMicrophone, /普通标签页/);
assert.equal(mediaRequests, 0);
globalThis.document.featurePolicy.allowsFeature = () => true;
await assert.rejects(openMicrophone, /站点设置.*Windows 麦克风隐私权限/);
assert.equal(audioClosed, 1);
permissionGranted = true;
const device = await openMicrophone();
assert.equal(mediaRequests, 2);
assert.equal(device.stream, mediaStream);
assert.equal(trackStopped, false);
device.stream.getTracks().forEach((track) => track.stop());
await device.context.close();
console.log("PASS: insecure context, embedded policy, microphone denial and retry");
