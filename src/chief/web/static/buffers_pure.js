
/* mirrors /delete: web scratch buffers only, never the primary */
const deletable = (s) => s.channel === "web" && s.thread !== "web:main";

/* a reply preview for the sidebar: markdown marks and line breaks dropped */
function plainSnippet(text){
  return text
    .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/^\s{0,3}(#{1,6}|>|[-*+]|\d+[.)])\s+/gm, "")
    .replace(/[*_`~]/g, "")
    .replace(/\s+/g, " ").trim();
}
