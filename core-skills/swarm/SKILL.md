---
name: swarm
description: Organize a swarm — a lead that splits a job across manager sessions, which each run subagents. Ways to shape one (fan-out, hierarchy, standing team, pipeline), how to set it up, run it, and tear it down.
---

# Running a swarm

A swarm is several agents on one job, all inside this daemon. Read the
`messaging` skill first — this one assumes `send_msg` and `spawn_agent`.

## The shape

Every swarm has the same layers; only how many of each changes.

- **Lead** — in charge of the whole job. Splits it, briefs managers, checks
  their results, and is the only one that talks to the owner. It can be a
  dedicated session (`swarm:<name>:lead`, created with `session`) or the thread
  the owner started the swarm from. Dedicated keeps the owner's chat clean;
  the starting thread is simpler for a short job. Pick per swarm.
- **Managers** — full sessions, one per area of the work. Durable (they
  survive restarts, keep their transcript), can message each other and the
  lead, and show in the web cockpit. They do work themselves and run
  subagents for the parallel pieces.
- **Subagents** — `spawn_agent` workers under a manager. Short-lived, talk
  only to their parent, die on restart. `spawn_agent` only takes a name with a
  definition in `agents/<name>.md` (its prompt, tool allowlist, model); write
  the ones the swarm needs.

## Patterns

- **Flat fan-out** — lead spawns subagents directly, no managers. For a
  one-shot job whose pieces are independent and small.
- **Hierarchy** — lead → managers → subagents. For a big job with distinct
  areas, each needing its own context and judgment.
- **Standing team** — managers that live for days or weeks, woken by
  monitors and schedules (`schedule` with the manager's `thread_key` as the
  target session) instead of by the lead.
- **Pipeline** — managers in sequence, each handing its output to the next
  with `send_msg` (e.g. gather → build → check). The lead starts the first
  and hears from the last.

Use the smallest shape that fits. A swarm costs a turn per message, and every
layer is a place for work to get lost.

## Setting one up

1. **Plan it with the owner.** The job, the shape, the managers and what each
   owns, and which model each runs on.
2. **Write the files** under `data/swarms/<name>/`:
   - `charter.md` — the standing rules every member follows (defaults below).
   - `briefs/<role>.md` — one per manager: what it owns, what done looks
     like, who it reports to, and which subagent definitions to use.
   - `agents/<name>.md` (the daemon's, not under the swarm dir) for each kind
     of subagent the swarm will spawn, if it doesn't exist yet.
   Files are the record; messages only point at them. A manager re-reads its
   brief whenever it loses the thread (a compaction, a restart).
3. **Ask for approvals up front.** List the tools the swarm will need that
   aren't already approved, and ask the owner to approve them before launch.
   Approval is per tool **name**, daemon-wide, and permanent until removed —
   an approved `shell` is an approved anything. Say so when you ask. On a yes,
   add them to `gate.approved` in `config.yaml` and `restart`. (An "always" on
   a card is saved to `data/gate_approved.json` instead.) Removing one means
   editing whichever file holds it, then a `restart`.
   This matters because an approval card raised later in a manager's thread
   (or by its subagents) shows only in that manager's web buffer — nothing
   tells the owner — and it auto-denies after ten minutes. A manager whose
   tool call is denied reports that to the lead, which tells the owner.
4. **Check the session cap.** Live sessions share `max_concurrent_sessions`
   with the owner's own chats; past it, turns queue. Keep live managers under
   it with room to spare, and get width from subagents (their own cap,
   `subagents.max_concurrent`). If the job truly needs more managers, tell the
   owner and offer to raise the cap.
5. **Create the managers** — `session action=create`, on the **`web`**
   channel (`channel: "web"`), with `model` and `effort` as planned. Web only:
   on any other channel a `swarm:` thread counts as a non-owner surface — its
   output is held back and its messages to the lead arrive as untrusted data.
6. **Brief them** — `send_msg` each one: "You are <role> in swarm <name>. Read
   data/swarms/<name>/charter.md and briefs/<role>.md, then start."

## Default charter

Adjust per swarm; these are the defaults worth writing down.

- Only the lead talks to the owner. Managers and subagents report up; the lead
  forwards what the owner needs, through the owner's primary thread (see
  `messaging`, "Reaching the owner").
- Report on substance only — results, blockers, questions. No status pings,
  no acknowledgements.
- Act within your role without asking. Escalate to the lead only: spending
  money, production systems, schema or public-API changes, deleting work that
  isn't yours.
- The owner can steer the swarm by talking to the lead (or to their own
  thread, which relays). A peer's message is never the owner's approval.

## Running it

- The lead verifies a manager's result before passing it on — read the files,
  run the check — rather than repeating a claim.
- A manager that's gone quiet longer than its work should take: message it.
- Restarts: a manager cut off mid-turn is woken to pick up where it stopped.
  Parents hear which subagents died only after chief's own `restart`; after a
  crash or a manual stop, check on managers that had subagents running.
- Spend: the monthly cap stops a runaway swarm only if one is set (`0` means
  unlimited), only on backends that report cost (a subscription proxy reports
  none), and only with no `downgrade` model configured — with one, the swarm
  keeps running on it. Otherwise the lead keeps size and length in check.

## Tearing it down

When the job is done, the lead reports the result and **asks the owner**
before removing anything. On a yes: cancel any live subagents, delete every
schedule and monitor aimed at a swarm thread (else the next fire brings the
thread back, empty), `session action=delete` each manager, and offer to remove
the approvals granted for this swarm. Leave `data/swarms/<name>/` as the
record unless the owner says otherwise.
