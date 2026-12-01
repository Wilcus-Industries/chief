# ARCHITECTURE — a map of yourself

You (chief) can edit your own source. This is the index: it names where each
capability lives so you change the right file instead of re-deriving the layout
every time. Human contributors and Claude Code sessions read the same map.

Edit with `write_file` / `edit_file` (they reach the whole filesystem, no
carve-outs), then `restart` to run the done-check and — on green — commit and
reboot into the change. **Read a file before you change it.**

Symbols are named rather than line-pinned throughout these docs. This repo edits
itself, so line numbers rot; grep the symbol.

## Where to look

| Doc | Covers |
|---|---|
| [LIFECYCLE.md](./LIFECYCLE.md) | inbound message → bus → dispatch → session → turn → tool loop → reply |
| [SECURITY.md](./SECURITY.md) | trust model, the gate, approvals, strangers, audit, budget, locks |
| [SUBSYSTEMS.md](./SUBSYSTEMS.md) | web UI, monitors, classifiers, subagents, peer messaging |
| [CONFIG.md](./CONFIG.md) | every config key, on-disk layout, the package registry |
| [EXTENDING.md](./EXTENDING.md) | recipes: tools, commands, packages, skills, hooks, MCP |
| [OPERATIONS.md](./OPERATIONS.md) | install, the service, releases + `chief update`, `chief-pkg` |
| [TESTING.md](./TESTING.md) | done-check, fixtures, the provider fake, meta-tests |

Working rules live in [`CLAUDE.md`](../CLAUDE.md); code conventions in
[`STYLEGUIDE.md`](../STYLEGUIDE.md); the rewrite's target design in
[`DESIGN.md`](../DESIGN.md).

## The shape of the thing

A minimal core — agent loop, sessions, events, gate, budget — plus installable
packages for everything else. Core runs natively on the host: no containers, no
migrations (the schema is created at boot).

```
adapters ──→ Dispatcher ──→ Session ──→ agent loop ──→ tools ──→ reply
   │             │                          │            │
   │             └──→ EventBus ──→ monitors │            └──→ gate → approvals
   │                                        └──→ hooks (packages)
   └── imessage · socket/cli · web
```

Every inbound path converges on `Dispatcher.handle`, and every reply leaves
through the adapter named on the `Message` that started it.

## Where things live

- **Sessions / transcripts** — sqlite at `data/chief.db`. Schema (`SessionRow`,
  `MessageRow`) in `src/chief/persistence/models.py`; every read/write op is a
  method on `MessageStore` in `src/chief/persistence/store.py`. `SessionManager`
  (`src/chief/agent/manager.py`) wraps the store with a live-session cache.
  A stored assistant message may carry a display-only `reasoning` key (the
  model's thinking, shown in the web UI). A stored user or tool message
  carries a `stamp` key beside its raw `content`:
  `[YYYY-MM-DD HH:MM:SS TZ, UTC±HH:MM]` in the host's zone, formatted once
  when the message *arrived*; `src/chief/agent/timestamps.py` builds every such
  message. A user message built more than `BACKLOG_SECONDS` (60s) after it
  arrived — an iMessage backlog polled after downtime, a turn queued behind a
  long one — adds `; read HH:MM:SS` inside the brackets (its date and/or
  `TZ, UTC±HH:MM` only when they differ from the first time), so the model has
  a "now" apart from the send time: the message's relative times ("in an hour")
  still count from the first time, but nothing is scheduled before the newest
  time in any stamp. The web history and anything else
  that reads `content` therefore sees what was said. **Anything that sends stored messages to a model must
  pass them through `provider.base.for_model()`**: it strips `reasoning` and is
  the one place a stamp is prefixed onto `content`, which keeps each message
  byte-identical across calls (prompt caching).
- **Model calls** — `src/chief/provider/`: `factory.py` builds the backends
  (`openrouter.py`, `anthropic.py`, routed by `router.py`) and wraps them in
  `sampling.py`, the policy every call goes through: it picks the reasoning
  effort and temperature a call sends, and when a provider refuses one it
  retries without it and turns it off in `config.yaml`.
- **Config keys** — `src/chief/config/` (`schema.py` holds the `Config`
  dataclass, `load.py` the loader, `write.py` the comment-keeping writer; the
  public surface re-exports from `chief.config`). Add
  a key here: its default is written once, on the dataclass, and `load_config`
  validates what `config.yaml` sets against it (see [CONFIG.md](./CONFIG.md)).
  `mcp_servers` in particular is a runtime value read straight from `config.yaml`.
- **System prompt** — the boot-static base is `src/chief/agent/prompt.py`
  (`system_prompt` + `ONBOARDING_SUFFIX`); `boot_prompt` there appends the
  host's own notes after it — the stamp explanation (`STAMP_NOTE`, defined
  beside `stamp()` in `timestamps.py`; it says what the sent and read times
  mean, that a message's relative times count from the sent time, that the
  newest time in any stamp approximates now, and that nothing is scheduled
  before it) and the skill one-liners — so a
  `data/system.md` override cannot leave them out. A subagent's `PREAMBLE`
  carries `STAMP_NOTE` too. The *per-turn* message (soul on top, then base +
  origin note, then package hook blocks) is assembled fresh each turn in
  `Session._assemble_system`. **It is never persisted**, so prompt and package
  edits apply to existing threads on the next turn.
- **Agent-loop hooks** — `src/chief/hooks/`: `registry.py` (the store),
  `runner.py` (timeout-bounded execution, `<hook>` rendering, system assembly),
  `context.py` (`HookContext` and the per-turn `TurnContext`), `loader.py` (the
  boot importer), `posttool.py` (the post_tool screen: annotate or veto a tool
  result before the model reads it), `pretool.py` (the pre_tool seam: a
  package decides a gated call before its card; `GatedTools` calls it),
  `../boot/hooks.py` (the registry assembly `build_app` calls). A package opts
  in with a `hooks:` block in its manifest. **Only `Session._one_turn` fires the
  turn hooks — subagents never do;** `post_tool` and `pre_tool` run on subagent
  calls too, as they ride the tool loop and the gate.
- **Skills** — one directory per skill under `skills/`, each a `SKILL.md`.
  Loader/validator: `src/chief/skills.py`. The prompt carries only one-liners;
  `load_skill` pulls a full body. `skills/` is **untracked instance data** —
  chief edits its own copies. Tracked sources are `core-skills/` (core's own,
  seeded on boot when missing) and `packages/*/skills/`.
- **Native tools** — registry and dispatch in `src/chief/tools/registry.py`
  (re-exported from `src/chief/tools/`). The default set is assembled by
  `register_native_tools` in `src/chief/boot/tools.py` and wired at boot in
  `src/chief/boot/app.py`. Each tool's spec + handler lives with its feature
  (`src/chief/monitors/tools.py`, `src/chief/agent/session_tools.py`); the
  featureless file tools are `src/chief/tools/files.py`. Peer messaging
  (`send_msg`) is `src/chief/peers/`; async subagents (`spawn_agent`) are
  `src/chief/subagents/` (`pool.py`,
  `run.py`, `drive.py`), wired by `src/chief/boot/peers.py`. The host `shell` tool
  is `src/chief/tools/shell/service.py` over `src/chief/tools/shell/host.py` +
  `src/chief/tools/shell/frame.py`.
- **Owner slash commands** — `CommandSet` in `src/chief/commands.py` (`/help`,
  `/clear`, `/prune`, `/model`, `/effort`, `/compact`, `/context`, `/tasks`,
  `/cancel <id>`, …). These run *before* a turn.
- **Packages** — bundled under `packages/`, cloned under `data/packages/`; loader
  is `src/chief/pkg/loader.py`. Discover with `chief-pkg` (`src/chief/pkg/cli.py`).
  Install/uninstall are **document-driven** — follow the package's `INSTALL.md`
  with your file tools, record installs via `chief.registry_apply`, then
  `restart`.
- **Standing chief up as its own user** — `src/chief/install/`: `account.py` +
  `account_steps.py` (the pure, pinned plan), `session.py` (disk encryption →
  auto-login or the documented screen-share reconnect), `dedicated.py` +
  `dedicated_ask.py` (ask, show, run), `posture.py` (the boot check, surfaced by
  `chief status` and `web/status_routes.py`).
- **Updating yourself** — `src/chief/install/`: `releases.py` (version + tag
  resolution), `basepin.py` (the `refs/chief/base` pin and the advance-on-healthy
  record), `layer.py` (the three-way `merge-tree` application), `update.py`
  (the `chief update` command), `release.py` (`chief release`), `migrate.py`
  (the one-time crossover run at boot). Judgment lives in the `self-update`
  skill, not in a tool; the restart seatbelt is reused unchanged.
- **Boot wiring** — `src/chief/boot/app.py` (`build_app`, the table of contents) with
  infrastructure phases in `src/chief/boot/wiring.py` (MCP's in
  `src/chief/boot/mcp.py`). The entrypoint
  (`src/chief/entrypoint.py`) takes a single-instance `flock` before `build_app`
  so a stray second daemon can't double-poll `chat.db` and double-answer.

## Self-edit: the restart pipeline

`src/chief/selfedit/` is the seatbelt:

- `pipeline.py` runs the done-check against your working tree, commits and writes
  the rollback marker on green, and **keeps your edits in place on red** so you
  can fix forward.
- `recovery.py` holds the rollback marker and fires the deferred restart;
  `rollback.py` undoes a restart whose boot failed.
- `notice.py` records the thread that asked, so the rebooted daemon reports
  "restart success" — or the rollback — back to the right place.

The `restart` tool is the only way to make edits live. Python does not reload live
imports, so a half-finished tree cannot hurt the running daemon.

**The exec fires at the outermost boundary** — the dispatcher for socket/web, the
iMessage worker after the cursor is durable — never inside `Session.run_turn`
where the reply is still unsent. New turns are held while in-flight ones drain,
bounded by a timeout, then `os.execv`.

Rollback covers **repo files**, plus `config.yaml`: it is gitignored, so a boot
that fails after a restart puts back the `data/config-history/` snapshot the
daemon last booted on (the replaced config is kept under `data/config-failed/`). Other writes into
`data/`, `secrets/`, or outside the repo are gated but unversioned. A config
that loads and boots but is wrong has no automatic undo — use
`python -m chief.config_apply` rather than hand-editing.

The full working procedure — including `revert_edits` and what to do after three
red checks in a row — is in the `self-edit` skill. Load it before a self-change.

## Definition of done

```
uv run pytest && uv run ruff format --check . && uv run ruff check . && uv run mypy .
```

Production files stay **at or under 300 lines** — a CI-enforced cap. See
[TESTING.md](./TESTING.md) for the meta-tests that guard this doc set itself.
