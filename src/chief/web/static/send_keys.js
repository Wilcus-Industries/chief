
/* a composer keydown -> "send" | "interrupt" | null (null: the textarea's own
   behaviour, so Shift+Enter inserts a newline and an IME keeps its Enter) */
function composerKey(e, touch){
  if (e.key !== "Enter" || e.isComposing) return null;
  if (e.ctrlKey || e.metaKey) return "interrupt";
  if (e.shiftKey || e.altKey) return null;
  return touch ? "interrupt" : "send";
}
