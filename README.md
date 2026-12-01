# Chief

A minimal, self-hosted agent daemon you shape into whatever you need.

Chief is a small core plus packages. The same daemon can be a general assistant
on a Mac mini that you text, or a swarm of sessions on a Linux box working
through one specific job. What it becomes is up to the packages you install, the
config you set, and the edits you (or it) make.

It's single-owner: your machine, your keys, your data. There's no hosted version
and no multi-user mode.

Status: alpha. Things still move around until v1. The design is written up in
[DESIGN.md](./DESIGN.md).

## The core

The core stays small on purpose:

- **Agent loop** over a provider seam (OpenRouter ships by default).
- **Sessions**: one per thread, each with its own serial queue; threads run
  concurrently. Sessions can create other sessions, spawn subagents, and message
  each other (`session`, `spawn_agent`, `send_msg`).
- **Event bus, monitors, and schedules**: a monitor on a channel (a regex, a
  yes/no judgment, or a classifier) wakes the agent on matching events; cron and
  interval schedules cover recurring work.
- **Tool gate**: code, not prompt. Never/approve lists, with an approval card for
  anything in between. Fails closed.
- **Budget**: an optional monthly spend cap with a warning threshold; at the
  cap it refuses turns, or drops to a `downgrade` model if you configure one.
- **Audit log**: append-only, every tool call and approval.
- **Web UI** at `http://127.0.0.1:8130` for chat, approvals, and monitors.
  Password protected.
- **Self-edit**: Chief can change its own config, prompts, skills, and Python.
  Source edits are inert until `restart`, which runs tests/lint/types, commits,
  reboots, and rolls back if the new code fails to boot.

iMessage is built into the core too. It only works on macOS, and stays off
until the bundled `build-imessage` package sets it up.

Everything else (Google, a browser, memory, other channels) is a package. A
package can be as simple as a setup script, or walk an OAuth flow and configure
an integration. Ask for one in chat and Chief installs it. More live in
[chief-packages](https://github.com/Wilcus-Industries/chief-packages).

## What you can build

**A personal assistant.** Chief on a Mac mini with iMessage: you text it (in
your own self-chat, or as a contact if it has its own Apple ID), it watches the conversations you point it at, keeps a memory, and
handles errands on a schedule. The web UI is there for approvals and longer
work.

**A software swarm.** Chief headless on a Linux box with one job. A lead session
splits the work, spawns subagents or dedicated sessions for each piece, and they
coordinate over `send_msg`. Monitors and schedules keep it running without you.
The tool gate bounds what it can run; approve the tools it needs up front, since
an approval card nobody answers denies itself. A budget cap bounds spend if you
set one and configure no `downgrade` model (with one, it switches models and
keeps going).

## Install

macOS or Debian-family Linux:

```sh
curl -fsSL https://raw.githubusercontent.com/Wilcus-Industries/chief/main/bootstrap.sh | bash
```

Read the script before you run it. The URL above is the whole thing.

You need an OpenRouter API key to chat
(<https://openrouter.ai/settings/keys>). The first-run wizard asks for it, plus
a web password, a monthly spend cap, and an optional TypeSafe key for the
prompt-injection screen.

The one-liner installs prerequisites (Homebrew on macOS, apt on Linux), clones
Chief to `~/.local/share/chief` at the latest tagged release, runs the wizard,
offers Chief its **own system account**, installs the `chief` command and an
autostart service (launchd or systemd user unit, skip with `--no-service`),
starts the daemon, and opens the web UI. Running it again updates an existing
install instead of wiping it.

The account offer is interactive-only and easy to decline (`--single-user`, or
just answer no); the single-user install stays first-class. Taking it ends the
install before the daemon starts, with the remaining steps printed; details are
in [docs/OPERATIONS.md](./docs/OPERATIONS.md).

From a clone, `./install.sh` does the same without the prerequisite step.

## Running it

```
chief status     # service + web UI state
chief update     # apply the newest release onto this box's own edits
chief stop       # stop the daemon (chief start brings it back)
chief run        # run in the foreground instead of the service
chief wizard     # re-run the first-run wizard
chief account    # give Chief its own system user (interactive only)
chief uninstall  # remove service + launcher; --purge-data removes data too
```

The first conversation is the setup: Chief introduces itself and offers
packages. There's also a local socket client: `uv run chief-cli`.

## How a message flows

Every inbound message (web, iMessage, socket) becomes a `Message(channel,
sender, thread_key, text)` on the event bus and hits one turn loop. The reply
goes back out the channel it came in on.

The agent loop is Chief's own, not a vendor SDK. The default tool set is small
(`read_file`, `grep`, `write_file`, `edit_file`, `shell`, `restart`,
`revert_edits`, `session`,
`switch_model`, `end_turn_silent`, `monitor`, `schedule`, `load_skill`,
`spawn_agent`, `send_msg`); packages
register anything else, and package install itself is document-driven through
`shell` rather than a dedicated tool.

The done-check: `uv run pytest && uv run ruff format --check . && uv run ruff check . && uv run mypy .`.
Files are capped at 300 lines so the core stays small enough to read.

More detail is in [DESIGN.md](./DESIGN.md) and [docs/](./docs) (ARCHITECTURE,
LIFECYCLE, SUBSYSTEMS, SECURITY, CONFIG, OPERATIONS, EXTENDING, TESTING).
Contributions follow [CONTRIBUTING.md](./CONTRIBUTING.md) and
[STYLEGUIDE.md](./STYLEGUIDE.md), with the same done-check.
Releases are git tags.

## Security and privacy

Chief holds your keys and reads whatever you connect it to.

- By default it runs as **its own system user**, not as you: its shell tool,
  self-edit and file access carry its authority, not yours. You can still read
  and edit its code (shared group); you cannot read its credentials without
  escalating, and it gets no escalation at all. At install time you choose which
  of your directories it may read and write — the default is none. If you
  decline the account it runs as you, exactly as before.
- One documented exception to that boundary: it keeps **read** access to your
  message store, so monitors on your own conversations keep working.
- Single-owner. Unknown senders are logged (metadata only) and never wake the
  agent or get a reply.
- Secrets live in `secrets/` (one per file, `chmod 0600`) or env vars, never in
  tracked files.
- How Chief behaves is prompt and policy; what it's allowed to run is the tool
  gate, which is code. Approval cards appear on the surface you're chatting from.
- The bundled screening package runs a cheap-model check for prompt injection on
  untrusted content, and every public-facing package depends on it. It's a
  baseline; adjust it to your own threat model.
- Run Chief on a capable model. It's autonomous and edits itself, so a weak
  model will make messes. Be careful with standing `always` approvals. If you
  want the approval flow to work differently, ask Chief to change it.

## License

MIT, see [LICENSE](./LICENSE).
