import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const source = await readFile(new URL("../web/transcript.js", import.meta.url), "utf8");
const { mergeSegment } = await import("data:text/javascript," + encodeURIComponent(source));
const segments = new Map();
const segment = (revision, text, type = "transcript.partial", id = "01") => ({
  type, data: { segment_id: id, revision, text },
});

for (const [index, text] of ["建议", "建议周三", "建议周三上线"].entries()) {
  assert(mergeSegment(segments, segment(index + 1, text)));
  assert.equal(segments.size, 1);
  assert.equal(segments.get("01").text, text);
}
assert(!mergeSegment(segments, segment(2, "旧版本")));
assert(mergeSegment(segments, segment(4, "建议周三上线。", "transcript.final")));
assert(!mergeSegment(segments, segment(5, "迟到的临时结果")));
assert(!mergeSegment(segments, segment(4, "重复定稿", "transcript.final")));
assert(mergeSegment(segments, segment(1, "最终定在周五。", "transcript.final", "02")));
assert.deepEqual([...segments.keys()], ["01", "02"]);
assert.equal(segments.get("01").text, "建议周三上线。");
console.log("PASS: revisions, replay, finalization and segment ordering");
