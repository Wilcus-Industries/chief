
/* drop the oldest pending entry matching an inbound frame's text; returns
   whether one matched (a frame from another tab matches nothing) */
function settlePending(list, text){
  const i = list.findIndex((p) => p.text === text);
  if (i < 0) return false;
  list.splice(i, 1); return true;
}

/* drop entries history already shows — the backstop for an inbound frame this
   tab never saw (sent, then switched away; an SSE outage). Each entry noted how
   many owner rows carried its text when sent, so a higher count means it
   landed; identical texts settle oldest-first, one per extra row. */
function reconcilePending(list, ownerTexts){
  const count = {}, used = {};
  ownerTexts.forEach((t) => { count[t] = (count[t] || 0) + 1; });
  for (let i = 0; i < list.length; i++){
    const p = list[i], landed = (count[p.text] || 0) - p.seen;
    if (landed > (used[p.text] || 0)){
      used[p.text] = (used[p.text] || 0) + 1; list.splice(i--, 1);
    }
  }
}
