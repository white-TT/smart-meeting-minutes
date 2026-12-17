import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { readFile } from "node:fs/promises";

// 重放真实 HTTP 集成测试取得的事件，模拟浏览器剪贴板先拒绝再允许。
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const { host, events } = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const source = (path) => readFile(new URL("../web/" + path, import.meta.url), "utf8");
const moduleUrl = (code) => "data:text/javascript," + encodeURIComponent(code);
let app = await source("app.js");
for (const name of ["minutes-document.js", "transcript.js", "microphone.js", "voice.js"]) {
  app = app.replace('"./' + name + '"', '"' + moduleUrl(await source(name)) + '"');
}

const elements = new Map();
function element(tag = "div") {
  return {
    tag, hidden: false, textContent: "", children: [], setAttribute() {},
    append(...nodes) {
      this.children.push(...nodes);
      for (const node of nodes) if (node?.id) elements.set(node.id, node);
    },
    replaceChildren(...nodes) { this.children = nodes; },
    select() { this.selected = true; },
  };
}
const html = await source("index.html");
for (const [, id] of html.matchAll(/ id="([^"]+)"/g)) elements.set(id, element());
const get = (id) => elements.get(id);
if (!globalThis.crypto) globalThis.crypto = webcrypto;
globalThis.document = { getElementById: get, createElement: element };
globalThis.location = { href: "http://localhost/?meeting=" + host.meeting_id, origin: "http://localhost" };
globalThis.history = { replaceState() {} };
globalThis.sessionStorage = { getItem: () => JSON.stringify(host), setItem() {} };

let resolvePoll;
let retryRequested = false;
globalThis.fetch = (path) => {
  if (path.endsWith("/minutes-retry")) retryRequested = true;
  if (!path.includes("/events?")) return Promise.resolve({ ok: true, json: async () => ({}) });
  return new Promise((resolve) => { resolvePoll = resolve; });
};
let clipboardDenied = true;
let copied;
Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
  clipboard: { async writeText(text) {
    if (clipboardDenied) throw new DOMException("Permission denied", "NotAllowedError");
    copied = text;
  } },
} });

await import(moduleUrl(app));
const flush = () => new Promise((resolve) => setImmediate(resolve));
await flush();
async function deliver(batch) {
  const send = resolvePoll;
  resolvePoll = undefined;
  assert.equal(typeof send, "function");
  send({ ok: true, json: async () => ({ events: batch }) });
  await flush();
}

const failedAt = events.findIndex((event) => event.type === "meeting.state" && event.data.phase === "minutes_failed");
assert.ok(failedAt >= 0);
await deliver(events.slice(0, failedAt + 1));
assert.equal(get("minutes-retry").hidden, false);
assert.equal(get("minutes-retry").textContent, "使用已确认的转写生成");
const retained = get("transcript").children.map((row) => row.textContent);
assert.ok(retained.length);
await get("minutes-retry").onclick();
assert.ok(retryRequested);
await deliver(events.slice(failedAt + 1));
assert.deepEqual(get("transcript").children.map((row) => row.textContent), retained);
assert.equal(get("minutes").hidden, false);
await get("copy").onclick();
assert.equal(get("manual-copy").hidden, false);
assert.equal(get("manual-copy").selected, true);
assert.match(get("status").textContent, /请手动复制/);
const markdown = get("manual-copy").value;
assert.match(markdown, /基于部分转写/);
assert.match(markdown, /引用原文/);
clipboardDenied = false;
await get("copy").onclick();
assert.equal(copied, markdown);
assert.equal(get("status").textContent, "已复制纪要");
console.log("PASS: 部分纪要确认、转写保留、剪贴板拒绝与 Markdown 复制");
