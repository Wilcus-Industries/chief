# CONFIG — keys and on-disk layout

## How config resolves

`config.yaml` (install-local, gitignored) is seeded from `config.default.yaml`
(tracked template) on first install. `load_raw` returns `{}` when the file is
absent; `load_config` then collects **only the keys that are set** and has
pydantic validate them against the `Config` dataclass's annotations. A value of
the wrong shape raises `ConfigError` naming the yaml key
(`gate.never: Input should be a valid tuple, got 'shell'`). Pydantic
stops there: `Config` stays a plain frozen dataclass, and a `Config(...)` built
in code is not validated.

`_StrictLoader` raises `ConfigError` on any **duplicate mapping key** — PyYAML
would silently keep the last one, and three appended `obsidian_memory:` blocks in
production motivated the guard.

Precedence per key: `CHIEF_<KEY>` env var → `config.yaml` → the default on the
`Config` dataclass. A key written with an empty value (`web_port:` or `""`)
counts as unset, as does an empty env var. Three keys are refused when blank
rather than defaulted, because a wrong reading would fail silently:
`imessage.mode`, `update.autonomy` and `provider_backends`.

### Defaults live on the schema

Each default is written once, on the dataclass in `config/schema.py`; the load
path holds none. A field named `<block>_<key>` reads `<block>.<key>` for the
blocks listed in `_SECTIONS` (`config/load.py`), and any other field reads the
top-level key of its own name — so a new field needs a line in `schema.py` and
nothing else, unless it starts a new block or wants a `CHIEF_` override
(`_ENV_KEYS`). Range checks are annotations there too (`Ratio`, `PositiveInt`);
the judgement calls with their own messages stay in `config/coerce.py`.

`mcp_servers` has no env override and only a commented example in the template.
To add an MCP server you edit `config.yaml`
and restart. A stdio entry may also declare `env` (a `dict[str, str]`) and `cwd`
(a string path) — `env` is opt-in, not inherited: the child process gets the
MCP SDK's minimal default set (`PATH`, `HOME`, …) plus exactly the keys listed
here, never the daemon's own environment. Omitting both behaves exactly as
before. An entry may also declare `timeout` (seconds, any numeric type) —
how long `McpManager.connect` waits for that one server to become ready
before failing loudly; a server that resolves or builds dependencies on its
first launch can outrun the default. Omitting it gets
`DEFAULT_CONNECT_TIMEOUT_SECONDS` (30s, `chief.mcpclient.config`). A
timed-out connect cancels its supervising task and raises naming the server
(an `auth: oauth` server is then `disabled`, and `/login` says it failed to
start); the daemon logs it and keeps booting the rest. A `url` entry may declare
`headers` (name → string); a `${secret:name}` in a value is resolved at boot from
env `NAME` then `secrets/name`, and one that is missing or unreadable skips that
server only (see [EXTENDING.md](./EXTENDING.md)). `headers` on a `command` entry is refused.
A `url` entry may also declare `auth: oauth` (the only value) and `scopes` (a list
of strings): the server then logs in through the OAuth broker instead of failing on
a 401, and is parked as `needs_auth` until the owner logs in. An unknown `auth`
value, `auth` on a `command` entry, a server name outside letters/digits/`-`/`_`,
or malformed `scopes` skips that one server with a warning. The redirect URI the
login registers is `http://127.0.0.1:<web_port>/oauth/callback`. Any entry may
set `opt_in: true` (only a real boolean counts) to hide that server's tools from
every session until a session enables them with `session action=mcp`. Which
sessions see them is stored per thread in the database, not in `config.yaml`;
see [EXTENDING.md](./EXTENDING.md).

`web_host`, `web_port`, `skills_dir`, `agents_dir`, `classifiers_dir`, and
`imessage.db_path` likewise have dataclass defaults but no template line.

## Key table

| YAML key | Field | Type | Default | Env override |
|---|---|---|---|---|
| `models.<role>` | `models` | `dict[str,str]` | `{"default": "qwen/qwen3-coder"}` | — |
| `models.temperature` | `temperature` | `float` | `0.0` | — |
| `provider_base_url` | `provider_base_url` | `str` | OpenRouter v1 | `CHIEF_PROVIDER_BASE_URL` |
| `provider_backends.<n>` | `provider_backends` | `dict[str,BackendSpec]` | `{}` | via `api_key_env` |
| `provider_aliases.<n>` | `provider_aliases` | `dict[str,AliasSpec]` | `{}` | — |
| `db_path` | `db_path` | `Path` | `data/chief.db` | `CHIEF_DB_PATH` |
| `socket_path` | `socket_path` | `Path` | `data/chief.sock` | `CHIEF_SOCKET_PATH` |
| `max_concurrent_sessions` | same | `int` | `10` | `CHIEF_MAX_CONCURRENT_SESSIONS` |
| *(secret file)* | `openrouter_api_key` | `str` | `""` | `OPENROUTER_API_KEY` |
| *(secret file)* | `typesafe_api_key` | `str` | `""` | `TYPESAFE_API_KEY` |
| `typesafe.base_url` | `typesafe_base_url` | `str` | `https://api.typesafe.ai/v1` | — |
| `typesafe.model` | `typesafe_model` | `str` | `jev-latest` | — |
| `typesafe.screen_threshold` | `typesafe_screen_threshold` | `float` in `(0, 1]` | `0.5` | — |
| `typesafe.usd_per_mtok` | `typesafe_usd_per_mtok` | `float` | `0.042` | — |
| `typesafe.timeout_s` | `typesafe_timeout_s` | `float` | `10.0` | — |
| `typesafe.screen_tools` | `typesafe_screen_tools` | `tuple[str]` (fnmatch globs) | `[shell, spawn_agent, "mcp_*"]` | — |
| `gate.never` | `gate_never` | `tuple` | `()` | — |
| `gate.approved` | `gate_approved` | `tuple` | `()` | — |
| `gate.announce` | `gate_announce` | `bool` | `True` | — |
| `budget.cap_usd` | `budget_cap_usd` | `float` | `0.0` (unlimited) | — |
| `budget.warn_ratio` | `budget_warn_ratio` | `float` | `0.8` | — |
| `quiet_hours` | `quiet_hours` | `str` | `""` | — |
| `web_host` | `web_host` | `str` | `127.0.0.1` | `CHIEF_WEB_HOST` |
| `web_port` | `web_port` | `int` | `8130` | `CHIEF_WEB_PORT` |
| *(secret file)* | `web_password` | `str` | `""` | `CHIEF_WEB_PASSWORD` |
| `skills_dir` | `skills_dir` | `Path` | `skills` | `CHIEF_SKILLS_DIR` |
| `agents_dir` | `agents_dir` | `Path` | `agents` | `CHIEF_AGENTS_DIR` |
| `classifiers_dir` | `classifiers_dir` | `Path` | `classifiers` | `CHIEF_CLASSIFIERS_DIR` |
| `mcp_servers.<n>` | `mcp_servers` | `dict[str,dict]` | `{}` | — |
| `packages_dir` | `packages_dir` | `Path` | `packages` | `CHIEF_PACKAGES_DIR` |
| `packages_repo` | `packages_repo` | `str` | chief-packages repo | `CHIEF_PACKAGES_REPO` |
| `shell.timeout_seconds` | `shell_timeout_seconds` | `float` | `20.0` | — |
| `shell.output_limit` | `shell_output_limit` | `int` | `30000` | — |
| `hooks.timeout_seconds` | `hooks_timeout_seconds` | `float` | `10.0` | — |
| `hooks.disabled` | `hooks_disabled` | `tuple` | `()` | — |
| `imessage.enabled` | `imessage_enabled` | `bool` | `False` | — |
| `imessage.owner_handles` | `imessage_owner_handles` | `tuple` | `()` | — |
| `imessage.db_path` | `imessage_db_path` | `Path` | `~/Library/Messages/chat.db` | — |
| `imessage.poll_seconds` | `imessage_poll_seconds` | `float` | `2.0` | — |
| `imessage.mode` | `imessage_mode` | `str` | `self` | — |
| `imessage.owner_db_path` | `imessage_owner_db_path` | `Path \| None` | `None` | — |
| `imessage.self_handles` | `imessage_self_handles` | `tuple` | `()` | — |
| `compaction.ratio` | `compaction_ratio` | `float` | `0.95` | — |
| `compaction.keep_recent` | `compaction_keep_recent` | `int` | `20` | — |
| `compaction.default_window` | `compaction_default_window` | `int` | `60000` | — |
| `compaction.windows.<model>` | `compaction_windows` | `dict[str,int]` | `{}` | — |
| `compaction.message_budget` | `compaction_message_budget` | `int` | `90000` | — |
| `stream.channel_defaults.<channel>` | `stream_channel_defaults` | `dict[str,StreamPolicy]` | `{imessage,web: rich}` | — |
| `subagents.max_concurrent` | `subagents_max_concurrent` | positive `int` | `6` | — |
| `subagents.idle_timeout_s` | `subagents_idle_timeout_s` | positive `int` | `1800` | — |
| `peers.loop_warn_count` | `peers_loop_warn_count` | positive `int` | `8` | — |
| `peers.loop_window_s` | `peers_loop_window_s` | positive `int` | `600` | — |

`Config.default_model` is a derived property: `self.models["default"]`.

Notes on specific keys:

- **`models` is merged, not replaced** — the shipped `default` role plus the
  roles you set; a blank role counts as unset.
- **`temperature` is popped out of the `models` block**, not a sibling key.
- **Secrets never come from YAML.** `openrouter_api_key`, `typesafe_api_key`,
  and `web_password` read env first, then `secrets/<name>`. No TypeSafe key is
  first-class: classifiers use their model turn and the injection screen runs
  on `models.screen_fallback` (else `default_classifier`). Empty `web_password` means the web UI fails
  closed and no listener is built.
- **`provider_backends.<n>.kind`** is `openai` (default; any OpenAI-compatible
  `base_url`) or `anthropic` (native Messages API; `base_url` defaults to
  `https://api.anthropic.com/v1`). Any other kind, or an `openai` backend with no
  `base_url`, fails boot. The anthropic backend prices calls from a built-in
  per-model table (`chief.provider.anthropic_wire.PRICES`); an unlisted model
  is budgeted at the table's top rate (with a one-time warning), never 0. It
  sends no `temperature` — newer Claude models fix their own sampling. A
  backend's old `send_temperature` / `reasoning_effort` keys are ignored with
  one boot warning; sampling now lives on each alias (below).
- **`provider_aliases.<n>.effort` / `.temperature`** pick what calls to that
  model send (`chief.provider.sampling`). `effort` is the model's default
  reasoning effort, passed through unvalidated (`low` … `xhigh`, `max`, …);
  unset means `medium`, and `off` never sends one. `temperature: off` stops
  sending `models.temperature` to it. A bare `off`/`no` counts as off. Effort,
  first match wins: the alias's `effort: off`, then the thread's `/effort
  <level>` (kept on its session row; `/effort off` sends none, `/effort default`
  clears it, bare `/effort` says what is sent; the agent's `session` create
  `effort` seeds it on a new thread), then the alias's level, then
  `medium`. Background calls (compaction, classifiers, the screen) have no
  thread level. Wire: the `openai` kind sends a top-level `reasoning_effort`,
  the `anthropic` kind `output_config.effort`.
- **A refused setting turns itself off.** On an HTTP 400 whose error message
  names `reasoning_effort`, `output_config`, `effort` or `reasoning` as a word,
  the same call retries at `medium`; the thread's `/effort` is cleared and the
  owner told `<model> rejected <level>; using medium`. If `medium` is refused
  too, it retries without effort and `turn_off` writes `effort: off` on that
  model's alias (an unaliased model gets `{backend: default, model: <id>}`):
  `<model> doesn't take effort; turned it off in config.yaml` (or `… until
  restart` when the file could not be saved). A 400 naming `temperature` does
  the same for the temperature, if one was sent (the `anthropic` kind never
  sends it). Only the message counts (`error.message`, else the whole body when
  it is not JSON), never OpenRouter's `metadata.raw`, and with the model's own
  id cut out first, so an invalid-model 400 for `microsoft/phi-4-reasoning` is
  no refusal. Any other 400 reaches the owner with a hint to set those by hand.
- **`gate.approved` accepts `"*"`** to approve every tool; `gate.never` still wins.
- **`imessage.enabled` also requires `sys.platform == "darwin"`.**
- **`imessage.mode` picks which Apple ID chief speaks as** — `self` (default,
  today's install: the owner's own, chief texted through the self-chat) or
  `dedicated` (chief's own Apple ID in its own user session). `dedicated` turns
  off all four self-DM compensations at once: the self-chat query scope, the
  🤖 prefix on replies and its inbound filter, the twin-row dedup, and the
  out-of-band `imsg`/`osascript` send guard. A typo is refused at boot, not read
  as `self`. `owner_handles` keeps its meaning in both modes — it is still who
  chief answers as the owner.
- **`imessage.owner_db_path` + `imessage.self_handles` are the dedicated-mode
  dual-store reach.** With its own Apple ID chief has its own `chat.db`, so the
  owner's conversations — and the monitors on them — live in a store chief no
  longer owns. Setting `owner_db_path` makes chief poll that store read-only
  alongside its own; each store carries its own cursor, because rowids are
  per-store and one shared cursor swallows everything below the higher rowid.
  `self_handles` is the matching safety catch: **chief's own replies land in the
  owner's store as ordinary `is_from_me = 0` rows from chief's handle**, and
  dedicated mode has already turned off the 🤖 prefix that used to catch them,
  so rows from these handles are dropped when read from the owner's store. Set
  both or neither. This reach is a deliberate exception to the account boundary
  — see docs/SECURITY.md.
- **`quiet_hours` is `"HH:MM-HH:MM"`** and may span midnight; prompt-waking
  schedule fires inside the window defer to its end (command schedules run
  silently and are never deferred).
- **`compaction` threshold = `ratio * window`**, measured on the messages plus
  everything else each call sends (system prompt, tool specs, hook context),
  calibrated after every turn against the provider's reported prompt size. The
  window tracks the thread's *current* model, resolved per turn: a
  `compaction.windows.<model>` override wins; else it is fetched once from
  OpenRouter's `/models` metadata (OpenRouter-backed models only); else
  `default_window`. Set a `windows` entry for any model on a non-OpenRouter
  backend (a local proxy). `/compact` (and `chief compact <thread>`) forces a
  compaction now regardless of the threshold; `/context` shows how full the
  thread is against it. The owner is texted "Compacting before getting back to
  you…" when a threshold compaction is about to run on their thread.
- **`compaction.message_budget`** also compacts a thread whose audience is more
  than the owner (a group chat, a friend's 1:1, a monitor's named session —
  anything `policy.owner_audience` rejects) once its messages alone pass that
  many tokens; the leading summary note and the system prompt do not count.
  It keeps `keep_recent` messages plus the summary, as the window path does.
  `0` turns it off; owner threads only ever use the window.
- **`stream.channel_defaults` seeds the per-thread live stream policy** — each
  channel maps to `{deltas, tools, results: lazy|inline|off, send_guard}`,
  fields unset default off. `imessage` and `web` ship rich (the observer
  surfaces); unlisted channels resolve coarse (tick-only). A session row's own
  `stream_policy` override (the agent's `session` create tool) beats the channel
  default (`chief.policy.resolve`). It governs the **live stream only** — a bad
  `results` mode is refused at boot; `/history` always renders the full
  transcript regardless of policy.

### The owner_handles coercion trap

`_as_handles` turns `None`/`""` into `()`, a `str` into a 1-tuple, and a list into
per-element strings — but **raises `ConfigError` on an int or mapping**. This
matters because a bare `owner_handles: +15551234567` parses as the integer
`15551234567`, silently dropping the `+`. Quote handles.

## Writing config programmatically

- **`merge_config(updates, path)`** deep-merges into `config.yaml`. Recurses
  into dict/dict, replaces everything else. It is a ruamel round-trip, so every
  comment and the layout survive; a new nested key goes first in its block, so
  the comments above the next section stay put. The file is replaced by an
  atomic rename (its mode kept) only once the result loads through
  `load_config`; otherwise it raises `ConfigError` and the file is untouched.
  A symlinked `config.yaml` stays a link: its target is what gets replaced, by
  this write and by the boot-failure restore alike.
- **`turn_off(path, alias, setting, …)`** is the same write, used when a
  provider rejects `effort` or `temperature`: it sets `<setting>: off` on that
  alias (creating `{backend: default, model: <id>}` for an unaliased model)
  and ends the line with `# auto: provider rejected <setting> (<date>)`. A
  failed write is logged, never raised.
- **`python -m chief.config_apply dotted.key=<yaml-value>`** is the CLI package
  installers must use. The RHS goes through `yaml.safe_load`, so bools, numbers,
  and lists work. All the arguments are one write, so keys only valid together
  (`imessage.owner_db_path` + `imessage.self_handles`) go in one call. It exists
  so `install.sh` scripts set keys byte-exactly instead of the model retyping
  YAML (#185).

**`config.yaml` is gitignored, so git is not what rolls back a bad config
write** — git only restores what it tracks, and tracking this file would push
`owner_handles` to a published repo. `data/config-history/` is the seatbelt
instead: on a boot that fails after a restart, the snapshot the daemon last
booted on is put back automatically (see below). The pre-restart config gate still stops a config
that will not *load*. Never hand-edit config from a package install; use
`config_apply`.

### Recovering a bad config

`data/config-history/` holds a timestamped copy of every `config.yaml` that
booted healthy, newest last, written only when the content changed — so the
directory is a record of changes, not of restarts. Deliberately plain files
rather than a git repo: `ls` is the history, `diff` is the diff, `cp` is the
restore.

```
ls data/config-history/                       # what changed, and when
diff data/config-history/<prev>.yaml config.yaml   # what this change did
cp data/config-history/<prev>.yaml config.yaml     # put it back, then restart
```

Restoring by hand, the newest entry is usually what is live now, so the one to
copy back is the second-to-last. The last 20 changes are kept. A config too
broken to boot never enters the history — every entry is one that *booted*,
which is not the same as one that was right: the config you most often need to
restore *from* is a bad one that came up fine (`gate: {approved: ["*"]}` parses
and boots).

**Automatic restore.** Every restart records, in its rollback marker, the
exact snapshot the running daemon booted on — matched by content, from the
running daemon's own data dir, so a new config that moves `db_path` or a
future-stamped entry cannot redirect it. If the booted config is not in the
history yet, the restart records it then; if even that fails, the `restart`
tool says the restart has no config undo. When the restart's boot fails, the
recovery puts that snapshot back on its own. The config it replaces is kept as
a new file under `data/config-failed/` (one per rollback, never overwritten,
never looser permissions than `config.yaml`), so a hand edit is never silently
discarded, and the restart notice on the requesting thread names both. Only
files named by the timestamp format, inside `config-history/`, count as
snapshots, so a hand-copied `known-good.yaml` in the directory is ignored.

If an undo fails (a stale `.git/index.lock`, a full disk), the marker keeps
just the part still owed and the next boot retries it. A retried code reset
runs only while HEAD is still the commit being undone, and never overwrites a
local edit (`git reset --keep`); a retry that fails stays owed, and it is
dropped only once HEAD moves, since the owner is then fixing the box by hand. With nothing undone,
chief does not re-exec itself; the service manager's relaunches keep failing
until `config.yaml` (or git) is fixed by hand.

## On-disk layout

### `data/` — gitignored wholesale, all daemon-written

| Path | Contents |
|---|---|
| `chief.db` | sqlite sessions + transcripts; schema created at boot, **no migrations** |
| `chief.sock` | unix socket for `chief-cli` |
| `audit.jsonl` | every gated tool call, and each MCP login step (`mcp_auth_*`: server + reason only) |
| `mcp-oauth-notified.json` | MCP servers the owner has already been told need a login (cleared by a successful login). Best effort: when it cannot be written the daemon logs that and remembers only until the next restart |
| `gate_approved.json` | persisted "always allow" set, minus config-approved |
| `installed.yaml` | package install registry |
| `config-history/` | a copy of every `config.yaml` that booted healthy (see above) |
| `config-failed/` | each config a failed boot was rolled back *from* (see above) |
| `packages/` | clone of `packages_repo`, pulled by `chief-pkg update` |
| `hooks/<package>/` | per-package hook scratch state |
| `system.md` | self-edited system prompt override |
| `memory/` | soul + memory vault (its own git repo when the package is installed) |
| `restart_notice.json` | the thread that asked for a restart |
| `chief.log` | daemon stdout/stderr on macOS / `--no-service` (systemd uses journald). The daemon's own lines are JSON, one object per line: `ts`, `level`, `logger`, `msg`, and `exc` on an exception |

Also gitignored at repo root: `.selfedit-pending.json` — the rollback marker,
written before every restart. Runtime state that must survive restart and must
never be committed.

### `secrets/` — `secrets/*` ignored, `README.md` tracked

One file per secret, no extension, `chmod 0600` by the wizard. Core files:
`openrouter_api_key`, `web_password`, optional `typesafe_api_key`. Package
secrets land here too.
`provider_backends[*].api_key_secret` resolves relative to this directory.
`mcp-oauth/<server>.json` is the one daemon-written exception: the OAuth tokens,
client registration and discovered endpoints (where the provider's token endpoint
is) of an `auth: oauth` MCP server (mode 0600, directory 0700). It is bound to the
server url and redirect URI — change either and it reads as absent, so the next
login registers afresh. Delete it, or `/logout`, to forget a login.

### Tracked directories

- **`skills/`** — one dir per skill with `SKILL.md`. Installed skills are
  **copies** of `packages/*/skills/*/SKILL.md`, re-synced by `chief update`.
- **`packages/`** — bundled packages, in core's git repo. Adding one here needs
  the owner's explicit approval; the default home is the chief-packages repo.
- **`agents/`** — one `<name>.md` per subagent.
- **`classifiers/`** — one `<name>.md` per classifier.

### `backups/` — gitignored

Memory tar dumps and credential backups. Not written by the daemon.

### `config.yaml` vs `config.default.yaml`

`config.default.yaml` is the tracked, heavily commented template, never read at
runtime except as the seed. `config.yaml` is gitignored specifically so wizard and
agent edits don't leave the tree permanently dirty — the self-edit pipeline
refuses to run against a dirty tree. The tradeoff is that the seatbelt can't roll
a bad config write back.

## The package registry — `registry_apply.py`

`data/installed.yaml` has shape `{name: {source: bundled|cloned}}` and is owned
exclusively by this module.

`load_installed()` is the single reader shared by boot, discovery, and verify.
Missing file → `{}`. A YAML error or non-mapping → **logged at ERROR** and `{}`.
The loud degradation is deliberate: an empty registry turns **every** package's
hooks off at once.

`apply()` is an idempotent read-modify-write that preserves other entries. CLI:
`python -m chief.registry_apply <name> [--source bundled|cloned] [--remove]`.

**Half-install detection:** the hook loader warns when a package's skills landed
at `skills/<name>/SKILL.md` but no registry entry exists — the failure mode where
the package appears to work (skills answer) while its hooks never load.
