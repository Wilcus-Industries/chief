# SECURITY — trust, the gate, approvals, budget

Read this before changing anything that decides whether a tool runs. Nearly every
rule here is fail-closed on purpose, and several exist because a specific bug got
through once.

## The trust model in one paragraph

Trust is **identity-derived, and identity is decided by the adapter, not by a
central authority**. `sender == "owner"` is the only authorization decision in the
system. Three places mint it:

- `adapters/imessage.py` — owner when the row is in the owner's self-chat or the
  sender matches a configured owner handle.
- `adapters/socket.py` — unconditional. The local Unix socket *is* the trust
  boundary.
- `web/app.py` — unconditional, gated only by the session cookie check.

Everything downstream trusts that string. If you add a channel, you are adding a
fourth place that can mint owner trust — treat it accordingly.

Three sender values matter (`dispatch.py`): `owner`, `system`, and anything else
(a stranger).

## The non-owner output rule — `policy.owner_audience` (PRD #308)

Who *triggers* a turn and who *hears* it are separate questions. A thread's
audience is the owner only when `owner_audience(channel, thread, owner_handles)`
says so: `web`/`cli` always, an iMessage (or any) thread only when its key is an
owner handle (the owner's 1:1 / self-chat). Everything else — a stranger's 1:1, a
group, an unknown package channel — is a non-owner audience, and **nothing is
auto-sent there, whoever triggered the turn**: a peer message, a monitor or cron
wake, or the owner typing into that thread from the web cockpit. The dispatcher
runs such a turn *quiet*: no deltas, final text, notice, error reply or command
answer reaches the adapter; the hub frames still fire, so the cockpit (always the
owner) sees everything. Tool announcements are skipped there too, and on the
owner's own iMessage thread too, except a refusal ("denied by the gate"), which
still reaches the owner there: a text per ordinary tool call is noise on a phone
(`gate_surface.channel_announcer`). Reaching a non-owner always takes a
deliberate, gated tool call. The web cockpit's send-guard confirm still fires on
such a thread, now to say the reply stays in the cockpit.

**Cards in a non-owner thread** (`gate_surface.approval_asker`) render only in the
cockpit (the hub tap, replayed by `/events` to a late watcher), and a one-line
pointer — "approval pending in thread X — answer in the web cockpit" — goes to the
owner's primary surface (`owner.primary_target`: the iMessage self-chat,
else `web:main`). The pointer is best effort; a send failure is logged.

**Every direct `adapter.send` outside the dispatcher checks the audience too.**
The post-reboot restart notice (`entrypoint.report_restart`) goes to the
requesting thread only when it is an owner thread; a restart asked for from a
non-owner thread is reported on the primary surface instead, naming the thread —
its text carries a model-authored rationale. An MCP login link
(`mcpclient/auth_tools.build_broker`) is held to the same rule: asked for in a
non-owner thread, it goes to the primary surface, naming the thread.

## The gate — `gate.py` (decides), `gate_text.py` (what it says)

**Core gates by tool name only.** Its lists never inspect arguments; they are
only rendered into announcement and card text. Without a `pre_tool` hook, a tool
approved once with "always" is approved for every argument it will ever receive
— an approved `shell` is an approved *anything*. A `pre_tool` hook (step 3
below) is the one place arguments can decide, and it sees approved tools too.

`GatedTools.dispatch` decides in strict order:

1. **Unknown tool name** → record `unknown_tool`, pass through to the registry for
   a helpful error. **A hallucinated name must never raise a card**, and must
   never be able to persist an "always" for a tool that doesn't exist.
2. **`policy.decide(name)`** — `never` → NEVER; a name in `CORE_APPROVED` →
   APPROVED; `"*"` or an exact name in `approved` → APPROVED; else ASK. **`never`
   is checked first and beats both the `"*"` wildcard and `CORE_APPROVED`.**
   `CORE_APPROVED` is a hard-coded two-name set — `server_login` and
   `server_login_complete`, the MCP OAuth tools — approved by core rather than by
   config because they only hand the owner a login link or take back what the
   owner pasted (see "MCP OAuth" below)
3. **`pre_tool` hooks** (`hooks/pretool.py`) — for every call not already NEVER,
   `CORE_APPROVED`, or `read_only`, *including* approved/"always" ones. ALLOW
   runs it (`hook:<pkg>:allow`, announced), DENY refuses it with `hook_denied`
   (`hook:<pkg>:deny`; its announce suffix is not the gate's, so iMessage stays
   silent), ASK cards it even if approved (`hook:<pkg>:ask+card:<answer>`),
   None falls through. Strictest verdict wins; a raising or slow hook is ASK.
4. **ASK + `read_only`** → auto-approved and announced (except on iMessage).
5. **ASK otherwise** → approval card. Deliberately *not* announced — the card
   already shows the call, and a second line would double it.
6. **NEVER** → returns an error *string* to the model, not an exception. The turn
   continues and the model sees the denial.

`ASK` is never terminal; it always resolves to NEVER or APPROVED.

**Separate denial strings** (`gate_text.py`; `hook_denied`, for a `pre_tool`
DENY, reads like a card decline — the owner can overrule it). A never-list hit and a declined
card both land on NEVER, so the string is the only thing that tells them apart —
and the right next move differs. Both forbid reaching the same effect another
way, which is the failure this replaced: a bare "denied" reliably had the model
retry through `shell` instead. `never_denied` additionally forbids editing
`gate.never` to lift the denial, since `self-edit/SKILL.md` otherwise teaches
config edits as routine. `card_denied` does *not* claim the owner typed "no" —
`Approval.DENY` also covers the 600s timeout, an unparseable answer, and a card
refused because one was already pending — and it leaves room for a retry the
owner explicitly authorises afterwards.

These are behavioural, not enforcement: a model that ignores them still hits the
gate on the next call. The enforcement is the list check above.

### pre_tool and auto-tool-approval — accepted risks

The `pre_tool` seam lets **any installed package** answer cards on the owner's
behalf — the owner's call: a package already runs in-process, so this adds no
power it lacked. `auto-tool-approval` (bundled) uses it for an owner-toggled
auto mode (`/auto-mode`, `/auto-mode-this-session`; off by default) in which
the `tool-approval` classifier answers ALLOW/DENY. What keeps it honest:

- The judge sees user and assistant messages, never tool results, and labels
  each by its stored `sender` (`provider.base.SENDER_KEY`), set by code where
  the message arrives — owner turns and owner injections are `owner`, wakes and
  peer injections `system`, subagent briefs `agent`. Every body is
  HTML-escaped, so no text can forge an owner block. Only an `owner` block can
  approve; the owner overrules a DENY by saying so in chat. The one scoped
  exception: a subagent's brief is pinned atop its judge input and stands in
  for the owner's ask, since its `spawn_agent` call was itself judged.
- A classifier failure is ASK (a card), never an allow.

Accepted by the owner, not defended: there is **no hard floor** — in auto mode
the judge alone decides self-edit, restart, config edits, sends to other
people, and edits to its own prompt (`classifiers/tool-approval.md`) or mode
file. Put anything that must never run unasked in `gate.never`. TypeSafe, when
configured, receives the owner's recent messages, the call's arguments, and
the session name (an iMessage one can be a contact's handle).

### read_only is a narrow promise

`ToolSpec.read_only` means "a pure read — no filesystem write, network, state, or
send". It is the only thing *core* auto-approves (a `pre_tool` hook can too,
above). Exactly four tools set
it today: `load_skill`, `read_file`, `grep`, `end_turn_silent`. `model_tools.py` leaves it False on
purpose and comments why — it is gray by construction, so the gate should ask.

Setting `read_only=True` on a tool is a security change. Treat it as one.

### Persisting "always"

The live set is a mutable `set` on `GatePolicy`. Config-sourced and file-sourced
approvals are unioned at boot, and **only the delta is written back**:
`save_approved(policy.approved - config_approved, path)`. If you drop that
subtraction, config entries get baked into `data/gate_approved.json` and removing
them from config silently stops working.

### Scope gotcha

`GatedTools` is per-session, but `policy`, `audit`, and `approvals` are **shared
singletons**. An "always allow" answered in one thread applies instantly to every
other thread, on every channel.

`dispatch()` ignores its own `context` parameter and always uses `self._context`.
Passing one does nothing.

## Approvals — `approvals.py`

**Cards ride the session's own channel, and mirror to the dashboard (#267).**
`gate.approval_asker`'s `ask` closure resolves `dispatcher.adapter(ctx.channel).send`
so the card appears wherever the conversation is happening, *and* calls the
dispatcher's `tapped()` to push an `approval` frame to any dashboard client
watching that thread — the same tapped-in path a turn's own frames take. The
owner answers by replying normally on the origin channel, or from the
dashboard's card buttons (`POST /approve`), which calls `ApprovalBroker.resolve`
directly — the identical broker a text reply resolves, so first answer wins
regardless of which surface it came from; the loser's call is a no-op (`resolve`
returns `False`, the route reports 409). A client that taps into a thread after
the card was raised still sees it: `GET /events?thread=` replays
`ApprovalBroker.pending_question` as an immediate `approval` frame, and the
`ask` closure emits `approval_resolved` once answered so the dashboard clears it.

**Storage: none — purely in-memory**, keyed by thread (now storing the question
text alongside the future, for that replay). A pending card does not survive a
restart, and since self-edit can `execv`, an in-flight card is silently lost.

Fail-closed, four ways:

- Timeout (`APPROVAL_TIMEOUT_SECONDS`, 600s) → DENY.
- Unparseable answer → DENY.
- A second concurrent card on the same thread → denied outright without even
  being sent. At most one pending card per thread.
- `finally` frees the pending slot on every exit path.

`ALWAYS_ANSWERS` is checked **before** `YES_ANSWERS` so "always" wins rather than
matching as a plain yes. That ordering is load-bearing.

**Only the owner answers a card.** `Dispatcher.resolve_approval` returns False
unless `message.sender == "owner"`, on every path (dispatcher and the iMessage poll
stage), so a stranger's "yes" in their own thread — or a group's — never approves
anything. The cockpit `/approve` resolves the broker directly.

**Subagent cards** key on and render on the *parent's* thread (the run's
`ToolContext` is the parent's, plus `subagent=<id>`), following the rule above when
the parent thread is non-owner. Known limit: one pending card per thread, so a
subagent card and a parent card open at once means the second is denied unsent.

**Careful with `resolve`:** it returns `True` only when it actually consumed the
message — and `True` means *no turn runs*. Make it over-match and owner messages
get silently swallowed. It checks `future.done()` so a second answer to an
already-resolved card falls through into a normal turn.

### The deadlock this module exists to avoid

A turn blocked on a card holds the session lock. So the answer must be consumed
*before* the dispatcher starts a turn — `Dispatcher.handle` calls
`resolve_approval` as its very first statement, ahead of the stranger check and
commands. On a channel with a serialized per-thread worker (iMessage), it must
additionally happen at poll stage **before enqueuing the row**, or the answer
queues behind the very turn it would unblock.

## Strangers — `strangers.py`

The stranger policy is binary and lives in the dispatcher: sender is neither
owner nor system → log, publish, return. **A stranger never runs a turn** — no
model call, no tools, no cost. (What a stranger's words *can* reach — monitor
wakes — passes the injection screen below.)

`StrangerLog` persists exactly three fields: `channel`, `sender`, `thread_key`.
**Message content is never persisted.** That invariant is stated in three separate
docstrings; keep it.

Note the asymmetry: the bus payload *does* include the text, so stranger content
reaches monitors in memory while never hitting the DB. That is intentional — it
lets notify policy (e.g. a whitelist tier) be agent policy rather than hardcoded.

Group chats are never trusted. A group `sender` stays the raw handle and must
never map to `owner`.

**Only the owner's photos reach a model.** The injection screen reads text, so a
picture could carry instructions it never sees. `adapters/imessage_attachments`
stashes (converts with `sips` into `data/attachments/imessage/`) only photos
whose sender is an owner handle — in a 1:1, the self-chat, or a group — and a
monitor wake attaches only those. Anyone else's photo is never read from disk:
it shows as `[photo, not shown]`. The transcript stores photo *paths*
(`provider.images.IMAGES_KEY`); only the real model call loads them.

## Monitor scope — the prompt-injection boundary (`monitors/`)

A `classifier` predicate sends the event in context — the thread's recent
lines as a chat log, the sender's words verbatim — to a model, and that model's verdict decides whether chief wakes. The
stranger's text and the wake instruction share one prompt. **That is a
prompt-injection boundary, not a cost question.**

So: **a classifier-form monitor must declare a scope; a pattern-form monitor
must not.** A `code` predicate is local regex over one field — nothing leaves
the machine, so scanning every message leaks nothing. The asymmetry is the
point; don't "simplify" it into one uniform rule.

- Scope is `{"sender": ...}` or `{"thread_key": ...}` inside the JSON
  `predicate` — exactly one, exact match, compared case-insensitively. No
  normalization: the value must equal the event field as the adapter writes it
  (`+16505551212`, not `650-555-1212`), or the monitor is simply dead.
- `predicate.scope_values()` is the single definition of "has a usable scope",
  so the boot sweep and the runtime check can't disagree about an empty one.
  Blank or whitespace scopes are refused at creation and swept at boot rather
  than becoming monitors that report success and never fire.
- `build_predicate` refuses an unscoped classifier form with an `error: ...`
  string, and refuses a scope on the pattern form.
- `MonitorRouter.on_event` checks `in_scope` **before** `MonitorGate.evaluate`.
  Keep that order — after the gate, a model has already read the message.
- A judge's context window obeys the same rule (`WakeLog.judged`): a
  sender-scoped classifier reads only its named senders' lines plus the
  owner's and chief's own, never another group member's. A thread-scoped one
  reads the whole thread, as it already trusts every member.
- **Accepted exception — the wake, not the judge.** Once a monitor fires, its
  wake shows the whole thread since its last wake, so a sender-scoped
  monitor's wake also brings other members' lines into the woken (owner-path)
  turn. They are screened first and framed as untrusted, like every wake;
  the owner chose this (context is the point of the wake). Before, only the
  named sender's words reached that session.
- A classifier row with no usable scope matches nothing (`in_scope` fails
  closed — including a hand-written row scoping on *both* fields), and
  `disable_unscoped()` — run from `App.start` — disables it at boot, logging
  each by id and description at WARNING. `monitor list` shows every row with
  its scope, disabled ones included, so a swept monitor stays visible.

**Scoping to a group trusts every current and future member of that group.** A
group monitor has to scope on `thread_key`, because you cannot name who will
speak: group messages carry the raw handle as `sender` and the chat id as
`thread_key`. Everyone in that chat — including people the owner has never met,
and anyone added later without their involvement — reaches the judge. This is a
documented, accepted exception, not a bug. For 1:1 senders the rule closes the
path completely: an unknown sender can never reach a classifier, because the
owner cannot name a contact they do not know.

`MonitorRouter._send` wraps the wake's chat log in `UNTRUSTED_THREAD_OPEN` /
`policy.UNTRUSTED_CLOSE` markers, each
carrying a per-fire nonce so a sender can't type the close marker into their own
message and land the rest of their text outside the frame. It does this
because the wake dispatches as `sender="system"` and so takes the owner path in
`dispatch.handle` — a full turn, with external text as trusted-origin content.
The marker does not make injection impossible; nothing does. It is the cheapest
thing that helps, and it applies to every fire, not just groups.

## Injection screen — the code-enforced gate (`screen.py`, `monitors/gate.py`)

Inbound untrusted content is scored before the agent reads it: **monitor event
payloads** and the results of **external-sourcing tools** — by default `shell`,
every `mcp_*` tool, and `spawn_agent` (subagent turns get the same seam on their
own tool results; an *async* subagent's result arrives as a peer message, not a
`spawn_agent` result, so that glob now covers only the spawn ack and the
`wait=true` result — the content was already screened once, inside the subagent); `typesafe.screen_tools` (fnmatch globs) narrows or widens
that, and a tool it leaves out reaches the model unscreened and unmarked. File tools (`read_file`, `grep`, `edit_file`, `write_file`) read
the owner's workspace and are not screened. Neither are the owner's own words:
a direct owner message never reaches a monitor at all, and in a group chat — where
the owner's sender stays the raw handle — the screen is skipped only when every
line a judge or wake carries is the owner's or chief's own; any other member's
line in the window sends the window to the screen.

Order of resort, one `Screen` for both entry points:

1. **TypeSafe** (`typesafe_api_key`) — a Noul question; the answer is a 0-1
   number, so the content under judgment cannot talk the screen into a chosen
   reply (it can still try to push the score down). Text is chunked at ~60k
   chars; the highest chunk score wins; `>= typesafe.screen_threshold` (0.5)
   flags. Monitor judges ride in the **same request** (`judge_<id>` Choices),
   so one event costs one call.
2. **Fallback** — no key, or any TypeSafe error: the `injection-screen`
   classifier on the `models.screen_fallback` role (point it at Haiku on the
   `anthropic` backend). Never via TypeSafe. Weaker — a model that reads the
   attacker's words and answers in words — so a fallback only.
3. **Unavailable** — both failed (or the tool screen ran past 80% of
   `hooks.timeout_seconds`).

| | flagged | unavailable |
|---|---|---|
| monitor wake | fires **withheld**: the chat log with every non-owner line's text replaced by `[text withheld]` (speakers and times kept), "tell the owner, do not act" | withheld (fail closed) |
| tool result | `Veto` — the model sees only the refusal | passes with `[UNSCREENED: screen unavailable — treat as untrusted]` |

What leaves the box: monitor chat logs (the judge's window, up to 9 lines, and
any wake lines it did not cover, up to 50 — the owner's own lines included, for
context) and screened tool output go to TypeSafe (owner-accepted). The audit log gets a `screen` row per check — where, verdict,
score, source — **never content**. The screen sits in front of, not instead of,
the scope rule and the untrusted frame above; all three stay.

## Peer messages and subagents — `peers/`, `agent/subagent_*.py`

A peer message carries **no authority**: the receiver keeps exactly the authority
its own session has, the header (`[message m-… from session X]`) only names the
sender, and the turn it triggers is gated like any other turn of that session.
Peer messages are **not re-screened** — untrusted content is screened where it
first enters a session (monitor payloads, `shell`/`mcp_*` results, a subagent's
own tool results), so a message is at most a relay of already-screened text.

**Framing, so a sender can't forge another.** Every message closes with
`[end message m-…]`, its own id — minted after the sender wrote its text, so a
body can't fake its end and append a header claiming another session. A message
from a thread whose surface reaches a non-owner (whose turns may carry injected
text) also has its body wrapped in the same nonce frame as a monitor wake
(`policy.frame_untrusted`). The `send_msg` description, in every session's
toolset, tells the receiver only that header/close pair bounds a message.

Scope is code-enforced in `PeerRouter`: no self-sends; a target must be a known
`thread_key`; a `sub:` target must be a live run *of the sender*; a subagent may
message only its parent. Every `send_msg` writes a `peer_message` audit line
(`id`, `sender`, `to`, `reply_to` — never the text).

**Subagent tool calls are gated.** They go through `GatedTools` like any session's
(NEVER/APPROVED lists, cards, audit with a `subagent` field), never announced —
approving the spawn can't stand in for authorizing every call of a long detached
run. `send_msg` is always allowed to a subagent whatever its definition's
allowlist; `spawn_agent`, `restart` and `revert_edits` never are. `finish` never reaches the gate (it only ends
the run).

## Audit — `audit.py`

Append-only JSONL at `data/audit.jsonl`. `record(kind, **data)` prepends a UTC
timestamp and kind, serializing with `default=str` so odd values degrade instead
of raising.

The gate emits `kind="tool_call"` with `tool`, `arguments`, `outcome`, `thread`,
`channel`. `outcome` is the security-relevant field, with five shapes:
`unknown_tool`, `read_only`, `list:approved` / `list:never`, and
`card:deny` / `card:once` / `card:always`.

**Every executed or denied call produces exactly one audit line.** Never add a
gate branch that skips `_record`.

Known properties, so they don't surprise you:

- **Full tool arguments are written verbatim — no truncation, no redaction.**
  Secrets passed as tool arguments land in this file in plaintext.
- Synchronous blocking file I/O inside an async dispatch path, open/append/close
  per record.
- No rotation, no size cap, no locking.

## Budget — `budget.py`, `agent/turn_budget.py`

**Per calendar month, global — not per thread.** `thread_key` is recorded on spend
rows but never used for enforcement.

States: `EXHAUSTED` at `spent >= cap`, `WARN` at `spent >= cap * warn_ratio`, else
`OK`. **`cap <= 0` means unlimited**, and the default `budget_cap_usd` is `0.0` —
so the budget is **off by default**.

Enforcement happens at the top of `_one_turn`, before the provider call:

- `EXHAUSTED` and no `downgrade_model` → `refuse_over_budget` commits the user
  message and a refusal to the transcript and **never reaches the provider**.
- `EXHAUSTED` with a `downgrade` role model configured → the turn still runs, on
  the cheaper model. With downgrade set, the cap is a *degradation* trigger, not a
  hard stop.

Mid-turn, `SpendStop` (`agent/turn_budget.py`) counts the turn's own spend and
ends its tool loop after the batch that uses up what the cycle had left; an
empty reply becomes "stopped: the budget ran out mid-task". A turn that began
already exhausted (so is on the downgrade model) is left to finish.

Post-turn, `settle_budget` records cost and attaches a `notice` **only on a
transition into a non-OK state** — so the owner is warned at the OK→WARN and
WARN→EXHAUSTED edges, not every turn.

Two real limits worth knowing:

- **An OAuth-proxy backend reports no dollar cost, so `budget_cap_usd` is inert
  against it.** Zero cost means spend never accrues and the cap never trips. The
  budget only constrains metered (OpenRouter) traffic.
- The mid-turn stop is checked after each tool batch, so a turn overshoots the
  cap by at most one model call.

## Single-instance lock — `instance_lock.py`

Advisory non-blocking `flock` on `<data_dir>/chief.lock`. Prevents two daemons on
one data dir double-polling `chat.db` and answering every iMessage twice.

`flock` was chosen over a PID file because the OS releases it when the holder
exits — SIGKILL, crash, or the self-edit `execv` that replaces the image — so a
dead daemon can never wedge the next boot. No stale-PID liveness dance.

**The easiest way to break this module:** the returned handle must stay alive for
the whole process lifetime. Closing it — or letting it be garbage collected —
releases the lock. `entrypoint.py` assigns it to a local that is deliberately
never used again; the underscore prefix invites a linter or a tidy-up to delete
it, which silently disables the entire guard.

Ordering: acquired after `load_config()` (needed for the path) but before
`build_app` and `app.start()`. Nothing that touches the DB or polls a channel may
run before it. `AlreadyRunning` is caught *before* the generic handler, so a lock
collision does not trigger the self-edit rollback path — a second instance is not
evidence of a bad self-edit.

## Web auth — `web/auth.py`

The only thing standing in front of `web/app.py` minting `sender="owner"`.

One password, one HMAC-SHA256 cookie (`chief_session`), both comparisons via
`hmac.compare_digest`. The secret is persisted at `secrets/web_session_secret`
(mode `0600`) so a restart doesn't log the owner out; rotating that file is the
"log out everywhere" lever.

**Fail-closed twice over:** `Auth.enabled` is `bool(password)` and both
`check_password` and `is_authed` AND against it — no password means nobody can
ever log in. And at wiring, the app is only built `if config.web_password`, so
with no password **no HTTP listener exists at all**.

Default bind is `127.0.0.1:8130` — loopback only. `web_password` is deliberately
**not** read from YAML: only from `CHIEF_WEB_PASSWORD` or `secrets/web_password`.

`/app.css` and `/app.js` are intentionally unauthenticated; every other route
re-checks `is_authed` — except `/oauth/callback`, whose check is the link's
`state` instead (next section).

## MCP OAuth — `mcpclient/oauth*.py`, `token_store.py`, `web/oauth_routes.py`

An `auth: oauth` MCP server logs in through the SDK's own OAuth provider
(discovery, dynamic registration, PKCE) wrapped by `OAuthBroker`. Chief is a
**public client**: PKCE S256, no client secret, and the PKCE verifier exists only
in the daemon's memory for the life of one link.

**The model never sees the link.** `server_login` makes the broker send the
authorization link straight to the asking conversation's adapter and returns the
fixed text `login link sent to the owner`. So the model can neither leak the link
nor learn the `state` that ties a pasted address to it. A conversation whose
surface reaches a non-owner is never sent it (the non-owner output rule): the link
goes to the owner's primary surface instead, naming the thread that asked.

**`/oauth/callback` takes no password, on purpose** — the owner's browser arrives
from the provider with no session cookie. What stands in for the check is the
link's `state` (32 random bytes from the SDK): `OAuthBroker` matches the address's
`state` in constant time against the links this daemon opened and completes
nothing else. An unknown, missing, expired or already-used `state` is a 400; a
link is consumed by its first answer; a link lives 10 minutes; a newer `/login`
replaces it; HEAD is refused so a prefetch cannot spend it; the authorization
code is never echoed back. That is the login-CSRF defence: an attacker can't get
the owner's browser to complete *their* login without knowing a live `state`.

**The code in a transcript is accepted, reasoned.** A pasted callback address
carries a single-use authorization code. Pasted to the model it lands in the
transcript, and the gate audits `server_login_complete`'s arguments verbatim like
any tool's. That is tolerable because the code is spent the moment it is
exchanged and is useless without the PKCE verifier, which never leaves memory.
`/login <server> <address>` is the cleaner path — commands run before the model,
so the address reaches neither the transcript nor the gate's audit line.

**Tokens at rest.** `secrets/mcp-oauth/<server>.json`, mode 0600 in a 0700
directory, written tmp-then-replace, bound to the server url and redirect URI
(change either and it reads as absent). `/logout` revokes at the provider when it
advertises a revocation endpoint (best effort), then deletes the file and ends the
connection. The connection being ended can still refresh on its way out, so the
deletion is preceded by shutting its token store: a late refresh cannot write the
login back, and a restart cannot quietly reconnect as if nobody had logged out. The
notice flag file (`data/mcp-oauth-notified.json`) holds server names only.

**The file tools can read the token file.** Mode 0600 keeps other OS users out; it
does not keep the model out. `read_file` and `grep` are `read_only`, so the gate
auto-approves them, and they reach any file chief's OS user can — this one included
— with nothing screening what they return. A model steered by an injected prompt can
read the access and refresh tokens straight from `secrets/mcp-oauth/<server>.json`,
and the refresh token outlives the access token. "No token reaches the model" is
therefore a claim about the login flow only (what `server_login`,
`server_login_complete`, the notices and the audit trail carry), not about the file
at rest. The same holds for every other file under `secrets/`. `/logout` closes a
login that may have leaked only where the provider offers revocation; otherwise it
just deletes chief's copy, and the provider's own account settings are the way.

**`CORE_APPROVED`.** `server_login` and `server_login_complete` skip the approval
card (`gate.py`): they only ever hand the owner a link or take back an address
that must match a live `state`, and the worst a hostile prompt can do with them is
send the owner login links. `gate.never` still wins.

**Audit.** `mcp_auth_needed`, `_start`, `_complete`, `_fail` and `_logout` record
the server and a short reason — never a token, a code, or a URL carrying either.
The three the supervisor writes by itself (`_needed`, `_complete`, `_fail`) are best
effort: a log that cannot be written is warned about and skipped, so a full or
unwritable disk can leave a gap there but cannot end the supervisor. `_start` and
`_logout` run on the owner's request and fail where the owner can see it.

**Static headers.** Secrets reach a header only as `${secret:name}` (env `NAME`,
then `secrets/name`). The expanded values stay out of `ServerConfig.__repr__`, a
reference that is missing or cannot be read skips just that server, and the warning
names the header, never a value.

## Scheduled shell commands — `cron/tools.py`, `tools/shell/service.py`

A `command` schedule runs arbitrary shell with nobody present, so two things hold
it:

**Creation is the only control point.** The `schedule` tool raises its own card
before the row exists — independent of the gate's approved list, and refused
outright when no asker is wired. The card renders **both** the command and the
spec through `json.dumps`, so neither can draw its own `yes / no` line and bury
the real payload around it. Creation also parses the spec (`validate_spec`) and
refuses an unparsable one *before* the card — so a forged spec never renders, and
never persists a row that would raise on every tick of the schedule loop. A row
that raises anyway (written by hand, or predating this check) is logged and
skipped per schedule, so it cannot starve the schedules after it.

**Both shell paths carry the same guards.** `shell_guards` (today: the iMessage
`owner_send_guard` echo-loop seatbelt) are wired into the `shell` tool *and*, via
`guarded_runner`, into the unattended runner cron fires. A refused command never
reaches the shell; it returns exit code 126 and is logged. Reaching
`ShellService.run` directly bypasses the seatbelts — always wrap it.

## The account boundary — chief as its own system user (#286)

By default the installer gives chief its **own system account**, and its own
email-only Apple ID, so the owner texts it as an ordinary contact. Declining
falls back to the single-user install, which stays supported — but the account
is where several of the trust claims above actually get teeth.

What the boundary buys:

- **Chief's shell tool, self-edit and file access carry chief's authority, not
  the owner's.** Before, "chief made a mistake" and "the owner's home directory
  is gone" were the same event.
- **The owner cannot read chief's credentials without escalating.** The tree is
  owned by chief and shared with the group so the owner can still *edit the
  code*; `secrets/` is carved back out (`chmod -R go-rwx`) and is chief-only.
  The carve-out runs **after** the group sweep — reversed, it re-opens what it
  just closed (`install/account.py`). The sweep runs only while the tree is
  still the owner's: on a re-run where chief already owns it there is nothing
  to hand over, and chief could have planted a hard link or symlink for root's
  recursive pass to follow, so it is skipped.
- **The owner picks what chief may reach.** The wizard asks two questions —
  directories to read, directories to write — defaulting to **none**, applied
  as group permissions. Only existing directories strictly *inside* the
  owner's home can be granted — judged on the resolved path, so neither `~/..`
  nor a symlink out smuggles anything in, and the home root itself, `/`, and
  every system root are refused along with it (`chmod -R g+rwX /etc` would
  hand chief group-write on `sudoers`, which is the escalation the bullet above
  rules out). The path is resolved once and that exact path is checked,
  shown and granted. A grant is refused when any directory above it is owned
  by someone other than you or root or writable by others, sticky ones
  included (that account could swap the path, or place its own target, before
  the `chgrp`), and when anything inside it would hand chief more than the
  tree: an entry you do not own, anything writable by others (`chmod g+rX`
  never removes a write bit), a socket, pipe or device, a POSIX ACL (Linux,
  refused with `setfacl -b` advice, since chmod cannot clear one), or a file
  with a hard link to a name outside the tree, in either mode: chief could
  have linked an outside file in while it could write there, and a later read
  grant after `chmod -R go-w` would otherwise hand it over (and copying such a
  file to "break the link" hands over its contents just the same — delete a
  name you did not create). Symlinks inside
  are allowed: every grant step leaves a link it meets alone (`chgrp -R -P
  -h`, `chmod -R`, `find … ! -type l`). A write grant sets setgid while no
  directory is writable yet, then adds `g+w` deepest first, so nothing turns
  chief-writable while root still has paths under it to visit; that order
  only holds inside one tree, so overlapping grants (equal, nested, across the
  read and write lists, or overlapping chief's install tree) are refused,
  judged by inode so a case-insensitive disk's two spellings still match. A tree chief
  already has write access to can never be re-granted as is — chief could
  plant a link after the check — so the owner revokes the group write first
  (`install/grant_check.py`, `grant_reason`). **Gap:** macOS ACLs are not
  visible to the check (no stdlib API reads them), so the owner must not
  grant a tree that carries one.
- **Chief cannot choose which account uninstall deletes.** The record naming
  chief's account is sealed by root outside the tree, in a directory chief
  cannot write, and uninstall re-checks its ownership, mode, link count, every
  directory above it and the recorded uid before handing a name to `sudo
  userdel` (`install/account_steps.py`, `install/posture.py`). An older
  install's in-tree record is never trusted (docs/OPERATIONS.md).

### What the boundary does not cover

**It is accident-scoped, not adversary-proof.** The tree is chief-owned and
group-writable, so chief can rewrite every file in it — including
`src/chief/install/*.py`, `.git/hooks/*` and `.git/config`. The `chief` launcher
and any `git` command the owner types inside that tree run **as the owner**, so
chief-authored code executes with the owner's uid and the owner's cached sudo
timestamp. `chief update` is the documented deploy path and it goes through
exactly that. "Its mistakes stop at its own account" is true; "an injected chief
cannot reach the owner" is not, and this document does not claim it. Closing
that would mean re-execing the launcher under `sudo -u chief`, which is not what
ships today.

The corollary: **treat the tree as chief's code, not yours.** Read a self-edit
diff before running anything in that directory, the same way you would a pull
request from a stranger.

- **Chief gets no privilege escalation. None, not deferred.** When it needs a
  system package it tells the owner what to run. Granting package installation
  would be root-equivalent, because package scripts run as root.
- **Chief keeps read access to the owner's message store**
  (`imessage.owner_db_path`). This is a considered trade, stated plainly rather
  than hidden: the owner runs monitors on their own conversations, and that
  access already exists today, so refusing it would forgo an improvement rather
  than close a new hole. It is read-only, and it is the one dataset the new
  boundary does not cover.

The account never changes who is `owner`. Trust is still identity-derived from
the adapter (§1): under `imessage.mode: dedicated` the owner is an ordinary
correspondent whose handle is in `owner_handles`, and chief's own handles in
`self_handles` are dropped from the owner's store so chief cannot mistake its
own reply for input.

## The invariant list

1. **Fail closed everywhere.** Unparsed approval → deny. Timed-out card → deny.
   Second concurrent card → deny. No web password → no login and no listener.
   Lock contention → refuse to boot.
2. **`never` beats everything**, including `"*"`.
3. **Nothing a stranger sends ever runs a turn**, and **stranger content is never
   persisted**. **Nothing is auto-sent to a non-owner audience** — whoever
   triggered the turn — and **only the owner answers an approval card**.
4. **Nothing is auto-approved except tools explicitly marked `read_only=True`,
   the two `CORE_APPROVED` login tools, and calls an installed package's
   `pre_tool` hook ALLOWs** — and a hook can never touch `never`, `read_only`,
   or `CORE_APPROVED`, and fails toward a card.
5. **A hallucinated tool name never raises a card and never persists an "always".**
6. **Every executed or denied call produces exactly one audit line.**
7. **Announcement failure must never break a tool call.** Budget notices and the
   restart report are likewise best-effort.
8. **`system` senders run turns but are never published to the bus** — otherwise
   monitors trigger themselves in a loop.
9. **An unattended shell path is guarded exactly like the owner-driven one**, and
   a control card never renders attacker-shaped text unescaped.
10. **No unscoped classifier monitor ever reaches a model** — scope is checked
    before the classifier, and an unscoped row is disabled at boot.
11. **`secrets/` is chief-only, and the carve-out runs after the group sweep.**
    Reversed, the sweep re-opens it.
12. **Chief never escalates *on its own*.** No sudo rule, no broker, no approval
    flow — it reports what the owner should run. The boundary is accident-scoped,
    not adversary-proof: see "What the boundary does not cover".
13. **A non-interactive install never creates a system account.**
14. **An MCP login completes only against a live `state`.** The login flow hands
    the model no token or login link, and no `mcp_auth_*` audit line carries a code,
    token or URL. Two things sit outside that: a pasted address's single-use code
    can reach the transcript, and the file tools can read the token file itself —
    see "MCP OAuth", "Tokens at rest".

Tests for this layer: `tests/test_gate.py`, `test_approvals.py`,
`test_audit_and_bus.py`, `test_budget.py`, `test_instance_lock.py`,
`test_auth.py`, `test_dispatch.py`, `test_owner_audience.py`, `test_peers.py`,
`test_subagents_async.py`, and for MCP logins `test_mcp_oauth.py`,
`test_mcp_oauth_boot.py`, `test_mcp_token_store.py`.
