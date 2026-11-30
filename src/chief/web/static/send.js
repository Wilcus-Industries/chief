
const pending = {};  /* thread -> [{text, mode, seen}] sent, not yet taken */
const TOUCH = matchMedia("(pointer: coarse)").matches;
const PENDING_TAG = {queued: "queued", injected: "interrupt \u2014 next step"};
input.placeholder = matchMedia("(max-width: 640px)").matches
  ? "message chief \u00b7 / for commands"
  : "message chief   \u00b7   / for commands   \u00b7   " +
    (TOUCH ? "enter interrupts"
      : "shift+enter newline   \u00b7   ctrl+enter interrupts");

/* grow the textarea with its text, up to a cap; past that it scrolls */
function fitInput(){
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, innerHeight * 0.4) + "px";
}
input.addEventListener("input", fitInput);

function renderPending(){
  const box = el("queued"); box.replaceChildren();
  (pending[state.current] || []).forEach((p) => {
    const d = document.createElement("div"); d.className = "msg owner pending";
    d.append(span("who"), span(null, p.text), span("ptag", PENDING_TAG[p.mode]));
    box.appendChild(d);
  });
}

/* stored owner rows only: reconcilePending compares against stored history */
function ownerRows(text){
  return [...log.querySelectorAll(".msg.owner:not(.eph)")]
    .filter((d) => d.lastChild.textContent === text).length;
}

/* an inbound frame: the turn took the text, so it moves into the transcript */
function onInbound(thread, text){
  if (settlePending(pending[thread] || [], text)) renderPending();
  addMsg("owner", text);
}

async function send(interrupt){
  if (acceptCompletion()) return;
  const text = input.value.trim(); if (!text || input.disabled) return;
  const tk = state.current;
  const s = state.sessions.find((x) => x.thread === tk);
  if (s && s.send_guard &&
      !confirm(`This thread reaches ${label(tk)} on ${s.channel} — not you. `
        + `Chief's reply stays here in the cockpit; nothing is sent to them `
        + `unless chief uses a gated tool. Send it?`))
    return;
  /* a slash command is answered at once and never stored: show it now (its
     answer can beat this request's reply) as a client-only row */
  const cmd = text.startsWith("/") ? addEph("owner", text) : null;
  if (cmd) (sentCmds[tk] ||= []).push(cmd);
  const item = cmd ? null
    : {text, mode: interrupt ? "injected" : "queued", seen: ownerRows(text)};
  if (item){ (pending[tk] ||= []).push(item); renderPending(); }
  input.value = ""; fitInput(); hidePop();
  let outcome = null, reason = "network error";
  try {
    const r = await fetch("/send", {method: "POST",
      headers: {"content-type": "application/json"},
      body: JSON.stringify({thread: tk, text, interrupt})});
    if (r.ok) outcome = await r.text(); else reason = await r.text();
  } catch (err) { /* network down: treated like a refusal below */ }
  if (item && (outcome === "injected" || outcome === "queued")){
    item.mode = outcome;           /* an idle thread turns an interrupt into a turn */
  } else {
    const q = pending[tk] || [], i = q.indexOf(item);
    if (i >= 0) q.splice(i, 1);
    if (cmd && outcome !== "command"){             /* no answer coming */
      const w = sentCmds[tk] || [], j = w.indexOf(cmd);
      if (j >= 0) w.splice(j, 1);
    }
    /* a card answer: shown, but never streamed back or stored */
    if (outcome && !cmd && tk === state.current) addEph("owner", text);
    if (!outcome){                              /* failed: keep the draft */
      if (cmd) dropEph(tk, cmd);
      if (!input.value){ input.value = text; fitInput(); }
      notice("not sent \u2014 " + (reason || "server error"), "bad");
    }
  }
  if (tk === state.current) renderPending();
}

el("f").onsubmit = (e) => { e.preventDefault(); send(TOUCH); };
input.addEventListener("keydown", (e) => {
  const act = composerKey(e, TOUCH); if (!act) return;
  e.preventDefault(); send(act === "interrupt");
});
