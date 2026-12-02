# EXTENDING — recipes

Each recipe names the files to touch, the pattern to mirror, and the test to add.
Every one ends the same way: run the done-check.

```
uv run pytest && uv run ruff format --check . && uv run ruff check . && uv run mypy .
```

Two repo-wide constraints that shape every recipe:

- **Production files stay at or under 300 lines — CI-enforced** by
  `tests/test_styleguide.py`. Exceed it only with a
  `# styleguide: file-length — <justification>` comment in the first 5 lines.
- **Tool handlers return error strings; they never raise.**

## Add a native tool

1. Write the `ToolSpec` + async handler in a `register_<name>_tools(registry, ...)`
   function. **Mirror `src/chief/monitors/tools.py`** — one tool, an `action`
   enum, per-action inner coroutines, validation returning error *strings*.
2. Call it from `register_native_tools` in `src/chief/boot/tools.py`, passing
   deps through from `build_app`.
3. Set `wants_context=True` if the handler needs `thread_key` / `channel`.
4. Add an integration test that dispatches a **real `ToolCall` through a real
   `ToolRegistry`** (see `tests/agent/test_session_tools.py`).

**`read_only=True` is a security decision**, not a convenience flag — it means the
gate auto-approves without asking. It means "a pure read: no filesystem write, no
network, no state, no send." Only four tools set it today. When in doubt, leave
it False and let the gate ask.

## Add an owner slash command

Add a handler method to `CommandSet` in `src/chief/commands.py` and register it in
the `_commands` map.

Commands run **before** the turn, which makes this the safe place to mutate the
thread you are in — unlike the `session` tool, whose delete/clear refuse its own thread.

A handler returning `str` sends deterministically and ends there. Returning a
`Message` **rewrites the turn** (this is how skill invocation works). Returning
`None` means "not a command."

## Add a store or session op

Add the method to `MessageStore` (`src/chief/persistence/store.py`), then expose
it through `SessionManager` (`src/chief/agent/manager.py`) if a tool or command
needs it. Touch `src/chief/persistence/models.py` only for a schema change —
and remember **there are no migrations**; the schema is created at boot.

If the op deletes or clears session state, route it through `SessionManager._wipe`
rather than writing to the store directly. `_wipe` holds the session lock across
the store write to close a TOCTOU, and drops the in-memory cache — a DB wipe alone
is cosmetic while a loaded `Session` still holds the old history.

## Add an MCP server

**There is no tool for this — it is config.** `edit_file` the `mcp_servers` key in
`config.yaml` (a `url` for HTTP, or a `command` argv list for stdio), then
`restart`.

The next boot connects it and its tools appear as `mcp_<name>_<tool>`. A server
that fails to start is logged and skipped — a dead sidecar must not keep the whole
daemon down. Reconnects re-register tools with `replace=True`.

Optional per-server keys: `env` and `cwd` (stdio only; the environment is opt-in),
`timeout` (connect wait, seconds), and `session_context: true`, which sends each
tool call's calling session as `_meta` `chief/thread` + `chief/channel` — for a
server that keeps per-session state (the playwright package's one-tab-per-session
browser). A subagent's calls carry the session that spawned it. It is off by
default because thread keys are often phone numbers; only turn it on for a
server you trust with them. An opted-in server's tools cannot take an argument
named `context` (chief's context replaces it; registration logs a warning).

Any server can trim what it registers with `include_tools` / `exclude_tools`:
lists of fnmatch globs (case-sensitive) over the server's own tool names
(`get_portfolio`, not `mcp_robinhood_get_portfolio`). A tool registers only if it
matches an include (no `include_tools` = every tool) and no exclude. Every
registered tool's spec rides on every model call, so a 95-tool server costs
tens of thousands of prompt tokens. Filter to the tools chief actually uses. A
glob that matches no tool logs a warning (a typo would otherwise silently drop
a tool), and a malformed list skips the server like any other bad key.

**Giving one session a big server (`opt_in`).** `include_tools` trims a server
for *every* session. To give one session a large server without every other
session paying for its specs, mark it `opt_in: true`:

```yaml
mcp_servers:
  big:
    command: [big-mcp]
    opt_in: true   # hidden from every session until that session opts in
```

The two halves live in different places on purpose:

- **`config.yaml` says the server is hidden by default.** An `opt_in` server
  still connects once at boot like any other; its tools just aren't shown to,
  or callable by, a session that hasn't enabled them (a call by name returns an
  error saying so).
- **Each session's row says which threads see it.** A session enables tools with
  `session action=mcp mcp=["mcp_big_*"]`, globs over the *full* registered names
  (`mcp_big_search`, not `search`). `thread_key` defaults to the calling thread,
  so a session can enable them for itself, and any session can do it for
  another. `mcp=[]` hides them again; leaving `mcp` out reports the current list.
  It takes effect on that thread's next model call, with no restart, and
  survives restarts. A subagent sees what the session that spawned it sees.

`include_tools` / `exclude_tools` still apply first: a session can only see an
`opt_in` tool that registered at all. Servers without `opt_in` are unaffected.

A `url` entry may also send static `headers` (header name → string). Never put a
secret in one by value: write `${secret:name}` and the value is read at boot from
the env var `NAME` (upper-cased), then the file `secrets/name`. Only that exact
form expands — any other `${...}` is sent literally — and a secret that is missing
or cannot be read (say, `secrets/name` is a directory or not readable by chief)
skips that one server (logged, naming the header) while the rest of the daemon boots.

```yaml
mcp_servers:
  example:
    url: https://example.com/mcp
    headers:
      Authorization: "Bearer ${secret:example_token}"
```

### A server that wants a login (OAuth)

A server that sits behind OAuth (Robinhood's `https://agent.robinhood.com/mcp/trading`
is the motivating one) takes `auth: oauth`, and `scopes` if discovery needs help:

```yaml
mcp_servers:
  robinhood:
    url: https://agent.robinhood.com/mcp/trading
    auth: oauth
    scopes: [internal]   # optional: overrides what the server advertises
```

The name may use letters, digits, `-` and `_` only — it becomes
`secrets/mcp-oauth/<name>.json`, the server's tokens, client registration and
discovered endpoints (mode 0600). `auth` and `headers` are for `url` entries; on a
`command` entry the server is skipped (config) or the manifest fails validation
(package).

- **Boot never waits on a login.** A server with no good login is parked as
  `needs_auth`, `connect` returns at once with no tools, and the owner gets one
  notice on their primary channel — `Robinhood needs login. Say "connect
  robinhood" or /login robinhood.` — not repeated on later boots. A channel that
  does not take it within ten seconds is logged and skipped (the notice stays due
  for the next boot), so a hung channel cannot keep `/login` from being heard. The
  model's prompt lists the servers waiting.
- **Logging in.** Say "connect robinhood" (the model calls `server_login`) or send
  `/login robinhood` (the tools, `/login` and `/logout` exist only while some server
  has `auth: oauth`). Chief sends a login link to *that conversation* (to your
  primary channel instead when the conversation reaches someone other than you);
  the model is only told it went out. Approve it in a browser and the browser lands on
  `http://127.0.0.1:<web_port>/oauth/callback?code=…`. On the machine running
  chief's web UI that page says "connected". From a phone it fails to load, which
  is expected: copy the address it tried to open and send it back as
  `/login robinhood <address>` (no model call) or just paste it and the model calls
  `server_login_complete`. A link is good for ten minutes and a second `/login`
  replaces it. The tools appear live — no restart.
- **Staying logged in.** The access token refreshes on its own, across restarts
  too, a minute before it expires. A server that turns the token away early (or
  never said when it expires) gets one refresh and a reconnect first, the call that
  found out answering `error: mcp server '<server>' is not connected`. Only a real
  auth failure — the token endpoint refuses that refresh (a 4xx such as
  `invalid_grant`) — parks the server again (one notice, and a tool call in flight
  answers `error: <server> needs login; call server_login`). A network error, a
  5xx or a 429 — the token endpoint's included — is not a login problem: the
  stored login is kept and the connection takes the ordinary reconnect/backoff (a
  call in flight answers `error: mcp server '<server>' is not connected`). At boot
  the server fails to start, like any that is down, and is not retried until the
  next restart.
- **`/logout robinhood`** forgets the login: it asks the provider to revoke it when
  the provider offers a revocation endpoint (not all do), deletes the token file,
  and ends the connection, quietly. Its tools stay listed but answer with the
  login error until the next `/login`.
- Without a `web_password` there is no web listener, so the paste-back is the only
  path; that is fine, and it is the usual one from a phone.

The redirect URI is `http://127.0.0.1:<web_port>/oauth/callback`. Changing
`web_port`, or `REDIRECT_HOST` in `chief.mcpclient.oauth_types` (a provider that
only accepts `localhost` needs that one-line change), makes the next login
register afresh — a registration is only good for the redirect it was made with.
Security properties are in [SECURITY.md](./SECURITY.md).

## Add a classifier

Drop a `<name>.md` in `classifiers/` with frontmatter `name`, `description`,
`labels` (a YAML list), optional `model`; the body is the classification prompt.

**Quote `YES`/`NO` labels or rely on the label-safe loader** — plain YAML 1.1
coerces them to booleans. The loader handles it, but don't swap it for a stock
`SafeLoader`.

`validate()` runs as part of the self-edit done-check, so a malformed classifier
is rolled back rather than restarted into. There is no agent-facing tool;
core services call classifiers by name.

## Add a subagent

Drop a `<name>.md` in `agents/` with frontmatter `name`, `description`, optional
`tools` allowlist and `model`; the body is its system prompt.

Omitting `tools` grants every tool **minus `spawn_agent`, `restart` and
`revert_edits`** — hardcoded ahead of the allowlist, so a subagent can never spawn
another one, and never restart or roll back the daemon (a detached run has no turn
boundary for the restart to fire at).

A spawn is async by default: the run works detached and its result arrives at the
parent as a message (`wait=true` keeps the blocking form). The core `PREAMBLE` is
prepended to every definition's prompt — don't repeat it (it also explains the
time stamp its messages carry). A subagent can always `send_msg` its parent
regardless of `tools`, and its calls are gated on the parent's thread like the
parent's own. Output does not stream. Subagents never fire hooks. See
SUBSYSTEMS.md for the lifecycle (`finish`, idle timeout, cancel).

## Add a skill

One directory per skill under `skills/`, containing `SKILL.md` — YAML frontmatter
(`name`, `description`) plus a body. The prompt carries only the one-liner
descriptions; `load_skill` pulls the full body on demand.

`validate()` runs in the self-edit done-check, so a placeholder body is rolled back.

Note that installed skills are **copies** of `packages/*/skills/*/SKILL.md`.
`chief update` re-syncs them, but only for skills already installed, and it
refuses to overwrite a locally edited copy (see [OPERATIONS.md](./OPERATIONS.md)).

## Add a package

**Default answer: it belongs in the chief-packages repo, not here.** `packages/`
in core is only for packages whose skills document core internals, where a split
repo would let the two skew. Adding one to this repo needs the owner's explicit
approval.

A package is a directory with `manifest.yaml`:

| Field | Type | Notes |
|---|---|---|
| `name` | str | defaults to dir basename |
| `description` | str | required by the validator |
| `skills` | list[str] | package-relative paths |
| `config_keys` | list[str] | top-level config keys the package owns |
| `secrets` | list[str] | filenames expected under `secrets/` |
| `python_deps` | list[str] | **import** names (`yaml`), never dist names (`PyYAML`) |
| `hooks` | mapping | `{module, register}` |
| `mcp_servers` | mapping | `{<name>: {url}}` or `{<name>: {command}}` — exactly one. A `url` entry may add `auth: oauth`, `headers` (name → string; secrets only as `${secret:name}` refs, never by value) and `scopes` (list of str); `auth`/`headers` on a `command` entry fail validation |

Plus `INSTALL.md` / `UNINSTALL.md`, and ideally an `install.sh` for the
deterministic path.

Install is **document-driven** — there is no install tool. The agent reads
`INSTALL.md` and executes it. The flow:

1. `chief-pkg search` → path
2. read `manifest.yaml` + `INSTALL.md`, gather owner-facing questions
3. run `install.sh` when present
4. set config keys **only** via `uv run python -m chief.config_apply key=value`
5. `restart`
6. `chief-pkg verify <name>` must print "fully installed"

Uninstall mirrors it, and the **final step deletes `UNINSTALL.md` itself — the
vanished file is the completion signal**.

Bundled beats cloned on a name collision (`packages/` is scanned before
`data/packages/`). Editing a bundled package needs `chief update`, not
`chief-pkg update`.

## Add a package hook

Hooks let a package contribute per-turn context without touching core. Declare a
`hooks:` block in the manifest (`module` + `register`); `build_app` scans
installed, non-disabled packages and calls each `register(context, hooks)`.

Five kinds:

```python
PreTurnHook      = Callable[[TurnContext], Awaitable[str | None]]
SessionStartHook = Callable[[TurnContext], Awaitable[str | None]]
PostTurnHook     = Callable[[TurnResult, list[dict[str, Any]]], Awaitable[None]]
PostToolHook     = Callable[[ToolCall, str], Awaitable[Annotate | Veto | None]]
PreToolHook      = Callable[[ToolCall, ToolContext, Turn], Awaitable[Verdict | None]]
```

A package can also add owner slash commands: `@hooks.command("name")` on an
`async (args, message) -> str`. A name already taken (a built-in, or an earlier
package) is refused and logged, never replaced. Commands only ever reach the
owner — strangers never get past the dispatcher.

`HookContext` gives a package `provider`, `models`, `config` (**sliced to just
that package's `config_keys`**), `data_dir` (`data/hooks/<name>/`), `logger`,
`budget`, and `classifier`. Deliberately **no** sessions, gate, or self-edit
pipeline.

Reach for `classifier` before `provider` for any categorical judgement: it is
the same primitive monitors use, so you get label validation and retries, and —
the point — the prompt lives in an owner-editable `classifiers/<name>.md`
instead of a string constant inside your package. Ship the definition in your
package and have `install.sh` copy it into `classifiers/` without overwriting an
existing file. `obsidian-memory`'s `memory-relevance` gate is the worked
example.

`TurnContext` carries `user_text`, `messages` (the transcript *before* the
incoming turn, as a model is sent it: user and tool content lead with their
`[YYYY-MM-DD HH:MM:SS TZ, UTC±HH:MM]` arrival stamp, plus `; read HH:MM:SS`
for a user message that waited more than a minute, with its date and/or
`TZ, UTC±HH:MM` only when they differ from the first time), `sender`,
`thread_key`, and `channel`. `user_text` is the incoming text as written, with
no stamp.

Rules that matter:

- Every hook runs under `asyncio.wait_for`. A raise or timeout is logged and the
  contribution is **dropped**; siblings are unaffected. Don't rely on a hook
  always landing.
- Blocks are **sorted by package name** before rendering, so placement is
  deterministic regardless of load order.
- A `post_tool` hook may **annotate** (a `<hook>` note above the payload) or
  **veto** (the payload is withheld, the model gets your reason). It cannot
  rewrite the payload — any other return value is ignored, and the first veto
  wins.
- Contributed text **and tool payloads** are escaped — `<hook>` delimiters are
  entity-escaped and the source attribute is slugged. **Both may be
  attacker-influenced** (retrieved or relayed content), so the delimiter and
  attribution are trusted structure neither can forge: a fetched page cannot
  ship its own `<hook source="screener">` and impersonate the screener. Apart
  from those delimiters, an annotated payload reaches the model byte-for-byte.
- A `pre_tool` hook decides a call the gate would otherwise card, **and** one
  on the approved list ("always" / `"*"`) — never a `never`, `read_only`, or
  `CORE_APPROVED` one. Return `Verdict.ALLOW` (run, no card), `DENY` (refuse,
  no card), `ASK` (card, even for an approved tool), or None (no opinion: the
  lists decide). The strictest verdict across packages wins; a raise, timeout,
  or any other return counts as `ASK`. `turn.messages` is the live transcript
  and `turn.start` the index of the message that began the turn (messages
  injected mid-turn come after it); a user message's
  `sender` key (`owner`, `system`, `agent`; absent on old rows) is set by code
  and is the only trustworthy authorship signal. `auto-tool-approval` is the
  worked example.
- Keep the hook module import-light. It is imported at boot; do expensive imports
  lazily inside the hook body. `packages/obsidian-memory/hooks.py` is the
  reference shim.
- **Register the package** with `python -m chief.registry_apply <name>` or its
  hooks never load, even though its skills will answer — the half-install failure
  mode.

## Working with file tools and shell

`read_file` and `grep` are `read_only`. `write_file` (whole-file replace) and
`edit_file` (replaces **every** occurrence of `old`) are not.

**Writes have no repo confinement and no carve-outs** — `secrets/`, `.git/`,
`data/`, and off-repo paths are all reachable. Edits are inert until `restart`
runs the done-check. The approval gate is the only guard on where writes land.

The shell is one long-lived subprocess **per thread**, so `export`/`cd`/jobs
persist across commands. Notable behavior:

- Default timeout is 20s; pass the `timeout` arg for genuinely slow work
  (installs, clones, builds).
- A killed command returns **exit code 124 and loses its shell state** — a fresh
  shell spawns for the next command.
- Exit `137` means the shell died before the sentinel; `2` is a syntax error
  caught by a pre-flight `-n` check. That pre-flight exists because a command
  that leaves the shell mid-parse (unterminated quote, open here-doc) would
  swallow the sentinel and hang until timeout, losing the session over a typo.
  It is a fast-fail heuristic, **not** a security boundary — the gate is.
- The sentinel is randomized per process so command output can't spoof the
  boundary.
- `shell` is not `read_only`, so it raises an approval card until "always allow".
  It also carries `owner_send_guard`, blocking `imsg`/`osascript` commands that
  reference an owner handle (the iMessage echo-loop seatbelt).
