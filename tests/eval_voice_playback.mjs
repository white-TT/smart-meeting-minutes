import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const code = await readFile(new URL("../web/voice.js", import.meta.url), "utf8");
const { VoicePlayer, sendVoice } = await import("data:text/javascript," + encodeURIComponent(code));
const played = [];
globalThis.AudioContext = class {
  currentTime = 1;
  createDynamicsCompressor() { return { connect() {} }; }
  async resume() {}
  async close() { this.closed = true; }
  createBuffer(channels, size, rate) {
    assert.equal(channels, 1);
    assert.equal(rate, 16000);
    const data = new Float32Array(size);
    return { duration: size / rate, getChannelData() { return data; } };
  }
  createBufferSource() {
    return { connect() {}, start(at) { played.push({ at, sample: this.buffer.getChannelData(0)[0] }); } };
  }
};
const player = new VoicePlayer(async () => ({ closed: true }), (path) => path, () => {});
await player.start();
const pcm = Buffer.alloc(3200);
pcm.writeInt16LE(-16384);
const packet = { source: "A", pcm: pcm.toString("base64") };
player.play(packet);
player.play(packet);
player.play({ ...packet, source: "B" });
assert.equal(played[0].sample, -0.5);
assert.ok(played[1].at > played[0].at);
assert.equal(played[2].at, played[0].at);
player.stop();
assert.equal(player.context.closed, true);

const commands = [];
const port = { postMessage(command) { commands.push(command); } };
const node = { port, disconnect() {} };
let complete;
const calls = [];
const stop = sendVoice((url, options) => {
  calls.push([url, options.body]);
  return new Promise((resolve) => { complete = resolve; });
}, (path) => path, { createCaptureNode: () => node, source: { disconnect() {} } }, assert.fail);
const frame = new ArrayBuffer(3200);
const sent = port.onmessage({ data: frame });
await port.onmessage({ data: frame });
assert.deepEqual(calls, [["voice", frame]]);
complete();
await sent;
stop();
assert.deepEqual(commands, ["start", "flush"]);
assert.equal(port.onmessage, null);
console.log("PASS: PCM 解码、同源顺序、不同音源混播、背压和停止");
