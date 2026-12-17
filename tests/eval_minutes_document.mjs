import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const source = await readFile(new URL("../web/minutes-document.js", import.meta.url), "utf8");
const { buildMinutesDocument, toMarkdown, renderMinutes } = await import(
  "data:text/javascript," + encodeURIComponent(source)
);
const minutes = {
  topic: "上线安排",
  started_at: "2026-12-16T01:00:00Z",
  ended_at: "2026-12-16T01:10:00Z",
  participants: ["小李"],
  participant_count: 1,
  topics: [{ title: "排期", points: [
    { text: "测试进度影响上线日期。", evidence: ["03"] },
    { text: "活动窗口影响准备顺序。", evidence: ["04"] },
  ] }, { title: "只有任务的议题", points: [] }],
  decisions: [{ text: "周五上线", evidence: ["03"] }],
  actions: [
    { task: "检查 A | B\n清单", owner: null, deadline: "周四前", evidence: ["04"] },
    { task: "值班", owner: "小王", scheduled_for: "周五晚", schedule_basis: "inferred", deadline: null, evidence: ["02", "03"] },
    { task: "发布通知", owner: null, deadline: null, evidence: ["05"] },
  ],
};
const segments = new Map([
  ["01", { text: "周三的旧提议", final: true }],
  ["02", { text: "上线当天由小王值班。", final: true }],
  ["03", { text: "测试做不完，确定周五。", final: true }],
  ["04", { text: "周四前检查清单。", final: true }],
  ["05", { text: "也要准备发布通知。", final: true }],
]);
const blocks = buildMinutesDocument(minutes, segments);
const markdown = toMarkdown(blocks);
assert.match(markdown, /^# 上线安排/);
assert.match(markdown, /- 测试进度影响上线日期。 \[03\]\n- 活动窗口影响准备顺序。 \[04\]/);
assert.ok(markdown.includes("| 任务 | 负责人 | 时间要求 | 依据 |"));
assert.ok(markdown.includes("| 检查 A \\| B 清单 | 待确认 | 截止时间：周四前 | [04] |"));
assert.ok(markdown.includes("| 值班 | 小王 | 执行时间：周五晚（由最终决策推得） | [02] [03] |"));
assert.ok(markdown.includes("| 发布通知 | 待确认 | 待确认 | [05] |"));
assert.doesNotMatch(markdown, /旧提议|只有任务的议题/);
const appendix = markdown.split("## 引用原文")[1];
assert.match(appendix, /- \[03\] 测试做不完，确定周五。/);
assert.match(appendix, /- \[04\] 周四前检查清单。/);
assert.equal(appendix.match(/\[03\]/g).length, 1);
const empty = toMarkdown(buildMinutesDocument({ ...minutes, topics: [], decisions: [], actions: [] }, segments));
assert.match(empty, /暂无明确行动项/);
assert.doesNotMatch(empty, /引用原文/);

// 使用轻量 DOM 替身检查表头和引用按钮，避免引入浏览器依赖。
function node(tag) {
  return { tag, children: [], setAttribute() {},
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
  };
}
globalThis.document = { createElement: node };
const container = node("div");
const clicked = [];
renderMinutes(blocks, container, (id) => clicked.push(id));
function find(root, tag) {
  return [...(root.tag === tag ? [root] : []), ...root.children.flatMap((child) => find(child, tag))];
}
assert.deepEqual(find(container, "th").map((item) => item.textContent), ["任务", "负责人", "时间要求", "依据"]);
find(container, "button")[0].onclick();
assert.deepEqual(clicked, ["03"]);
console.log("PASS: Markdown 纪要、行动项表头、原文附录、页面引用");
