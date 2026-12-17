/** 按片段编号更新较新的修订，重放事件时保留已定稿片段。 */
export function mergeSegment(segments, event) {
  const { segment_id, revision, text } = event.data;
  const previous = segments.get(segment_id);
  if (previous && (previous.final || previous.revision >= revision)) return false;
  segments.set(segment_id, { revision, text, final: event.type === "transcript.final" });
  return true;
}
