
/* a collapsed activity group's one-line label: the newest tool call's name */
function groupLabel(tools){
  if (!tools.length) return "thinking";
  if (tools.length === 1) return tools[0];
  return `${tools.length} tool calls \u00b7 ${tools[tools.length - 1]}`;
}

/* within a few lines of the bottom counts as "following the output" */
function nearBottom(box){
  return box.scrollHeight - box.scrollTop - box.clientHeight < 48;
}

/* a bubble's text at its final: what streamed, unless the final extends it —
   a reply joined mid-stream (buffer switch, SSE reconnect) holds only its tail.
   With tool frames off one bubble spans several model calls; the final is then
   only the last call, so the streamed text is kept. */
function finalText(streamed, final){
  const joinedLate = final.length > streamed.length && final.endsWith(streamed);
  return !streamed || joinedLate ? final : streamed;
}

/* client-only rows still placeable: anchored past the stored rows means the
   transcript shrank (/clear, compaction), and they belonged to what it lost */
const liveEphemeral = (list, stored) => list.filter((e) => e.anchor <= stored);
