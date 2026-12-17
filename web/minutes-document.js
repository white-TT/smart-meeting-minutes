const headings = ["任务", "负责人", "时间要求", "依据"];

function timingLabel(item) {
  const labels = [];
  if (item.scheduled_for) {
    const source = item.schedule_basis === "inferred" ? "（由最终决策推得）" : "";
    labels.push("执行时间：" + item.scheduled_for + source);
  }
  if (item.deadline) labels.push("截止时间：" + item.deadline);
  return labels.join(" / ") || "待确认";
}

/** 网页和 Markdown 共用同一份文档结构，引用附录只收录正文用到的定稿。 */
export function buildMinutesDocument(value, segments) {
  const blocks = [
    { type: "heading", level: 2, text: value.topic },
    { type: "paragraph", text: "会议时间：" + new Date(value.started_at).toLocaleString("zh-CN") +
      " 至 " + new Date(value.ended_at).toLocaleString("zh-CN") },
    { type: "paragraph", text: "参与人（" + value.participant_count + " 人）：" + value.participants.join("、") },
  ];
  if (value.partial_transcript) blocks.push({ type: "paragraph", text: "基于部分转写" });

  const cited = new Set();
  function entry(text, refs) {
    refs.forEach((id) => cited.add(id));
    return { text, refs };
  }

  blocks.push({ type: "heading", level: 3, text: "讨论要点" });
  const discussions = value.topics.filter((topic) => topic.points.length);
  for (const topic of discussions) {
    blocks.push({ type: "heading", level: 4, text: topic.title });
    blocks.push({ type: "list", items: topic.points.map((point) => entry(point.text, point.evidence)) });
  }
  if (!discussions.length) blocks.push({ type: "paragraph", text: "暂无独立讨论要点。" });

  blocks.push({ type: "heading", level: 3, text: "决策事项" });
  if (value.decisions.length) {
    blocks.push({ type: "list", items: value.decisions.map((item) => entry(item.text, item.evidence)) });
  } else {
    blocks.push({ type: "paragraph", text: "暂无明确决策。" });
  }

  blocks.push({ type: "heading", level: 3, text: "行动项" });
  if (value.actions.length) {
    const rows = value.actions.map((item) => [
      entry(item.task, []), entry(item.owner ?? "待确认", []), entry(timingLabel(item), []),
      entry("", item.evidence),
    ]);
    blocks.push({ type: "table", headings, rows });
  } else {
    blocks.push({ type: "paragraph", text: "暂无明确行动项。" });
  }

  const sources = [];
  for (const [id, segment] of segments) {
    if (cited.has(id) && segment.final) sources.push({ id, text: segment.text });
  }
  if (sources.length) {
    blocks.push({ type: "heading", level: 3, text: "引用原文" }, { type: "sources", items: sources });
  }
  return blocks;
}

function escapeMarkdown(value) {
  // 文本一律按纯文本写入，防止表格分隔符、换行和标签破坏 Markdown 结构。
  return value.replace(/[\r\n]+/g, " ").replace(/[\\`*_[\]<>#|~]/g, "\\$&");
}

function inline({ text, refs }) {
  return [escapeMarkdown(text), ...refs.map((id) => "[" + escapeMarkdown(id) + "]")].filter(Boolean).join(" ");
}

export function toMarkdown(blocks) {
  return blocks.map((block) => {
    if (block.type === "heading") return "#".repeat(block.level - 1) + " " + escapeMarkdown(block.text);
    if (block.type === "paragraph") return escapeMarkdown(block.text);
    if (block.type === "list") return block.items.map((item) => "- " + inline(item)).join("\n");
    if (block.type === "sources") {
      return block.items.map(({ id, text }) => "- [" + escapeMarkdown(id) + "] " + escapeMarkdown(text)).join("\n");
    }
    const row = (cells) => "| " + cells.join(" | ") + " |";
    return [row(block.headings), row(block.headings.map(() => "---")),
      ...block.rows.map((cells) => row(cells.map(inline)))].join("\n");
  }).join("\n\n") + "\n";
}

/** 只创建文档需要的 DOM 元素，转写和模型文本通过 textContent 写入。 */
export function renderMinutes(blocks, container, openReference) {
  function element(tag, text = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }
  function fill(node, item) {
    node.textContent = item.text;
    for (const id of item.refs) {
      const button = element("button", "[" + id + "]");
      button.className = "ref";
      button.setAttribute("aria-label", "查看原文 " + id);
      button.onclick = () => openReference(id);
      node.append(button);
    }
    return node;
  }
  const nodes = blocks.map((block) => {
    if (block.type === "heading") return element("h" + block.level, block.text);
    if (block.type === "paragraph") return element("p", block.text);
    if (block.type === "list" || block.type === "sources") {
      const list = element("ul");
      for (const item of block.items) {
        list.append(block.type === "list" ? fill(element("li"), item) :
          element("li", "[" + item.id + "] " + item.text));
      }
      return list;
    }
    const wrapper = element("div");
    wrapper.className = "minutes-table-wrap";
    const table = element("table");
    const header = element("tr");
    for (const title of block.headings) {
      const cell = element("th", title);
      cell.scope = "col";
      header.append(cell);
    }
    const head = element("thead");
    head.append(header);
    const body = element("tbody");
    for (const items of block.rows) {
      const row = element("tr");
      row.append(...items.map((item) => fill(element("td"), item)));
      body.append(row);
    }
    table.append(head, body);
    wrapper.append(table);
    return wrapper;
  });
  container.replaceChildren(...nodes);
}
