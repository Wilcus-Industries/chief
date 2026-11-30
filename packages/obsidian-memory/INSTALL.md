# Installing obsidian-memory

Gives chief a long-term memory backed by an **Obsidian vault**: heading-chunked
notes indexed into a single persistent SQLite store that holds both halves of
retrieval — FTS5 keyword search and model2vec vectors via sqlite-vec — a
wikilink graph for "related notes", and an **owner-gated ambient recall hook**
that quietly surfaces relevant notes every few owner turns. The package code already ships in core (the `chief_obsidian_memory`
subpackage under `packages/obsidian-memory/src/`); this install pulls in its
Python dependencies, configures the vault, and turns the hook on.

## Read before installing — the trade-offs

State these to the owner and get an explicit yes; do not install silently.

- **Dependencies.** This adds `sqlite-vec`, `model2vec`, `obsidiantools` and
  `networkx` (and a ~30MB embedding model downloaded on first index). They enter
  the project as dependencies of the shipped subpackage. The owner accepts this.
- **One requirement that can fail.** The vector half is a loadable SQLite
  extension, and some Python builds are compiled without extension support.
  `install.sh` checks this first and aborts loudly, naming the interpreter,
  rather than installing something whose every search would raise. There is no
  fallback: if it aborts, use a different Python.
- **Owner-only by construction.** Ambient recall reads the owner's private
  vault, so the hook injects **nothing** on a non-owner turn (a monitor/cron
  `system` wake, a stranger). This is code-enforced, not policy. The one
  owner-granted exception is `obsidian_memory.ambient_threads`: a list of
  thread keys where a `system` wake may also recall. Strangers' own turns never
  do, even there. It lists *wake sessions*, not content sources: **every**
  monitor or schedule whose wake targets a listed thread gets recall, even when
  the text that triggered it came from another thread (a stranger's included),
  and that text becomes the recall query. The session still sees only pointers
  (path + heading), never note bodies. Empty by default; list a thread only if
  you accept that for everything that wakes it.
- **The index lives outside the vault** (one `.db` file under
  `data/hooks/obsidian-memory/index/`),
  so indexing never writes into the notes. Recall is read-only unless the owner
  grants writable paths (below); capability follows that config.

## Steps

Gather the parameters through the interview (steps 1–6), add the dependencies
and config (steps 7–8), then build the first index and verify (steps 9–10).

1. **Vault mode.** Ask whether chief should use the owner's **existing** vault
   or **create a new one** for chief (which the owner can also open in
   Obsidian — a shared vault). Either way the answer is exactly **one** vault:
   the code indexes a single vault end-to-end (only the first `vault_paths`
   entry is used), so get one absolute path and never record a second.
2. **Sync.** Ask how the vault syncs across devices — **git** (default,
   recommended: versioned, diffable), **iCloud**, **Obsidian Sync**, or
   **none**. This is the owner's setup, not chief's; just record it so the skill
   can advise.
3. **Layout.** Read `packages/obsidian-memory/docs/best-practices.md` with the
   owner and pick a note organization — PARA, Zettelkasten, MOC/atomic, or
   daily-notes. Fill in the gaps: which folders exist, where new notes go.
   Read that path exactly; do not write the file if it is missing.
4. **Index scope.** Confirm the include/exclude prefixes. The defaults exclude
   `.obsidian/`, `templates/`, and `attachments/`; add any private folders the
   owner does not want recalled.
5. **Writable paths.** Ask whether chief may *save* notes and, if so, into which
   vault-relative folder(s) (e.g. `inbox/`, `chief/`). Empty means **read-only**
   recall — chief recalls but never writes. Capability follows this config.
6. **Gate model.** Ask which model runs the ambient relevance gate — a binary
   RELEVANT/IRRELEVANT judgement made once per candidate, several times per
   firing. The default is **`openai/gpt-4.1-nano`** (fast, cheap, via
   OpenRouter — the router sends any non-aliased model there). Recommend the
   default; a small model is right for a binary gate, and pinning it keeps the
   gate off the agent's big `default_classifier` model (which can route over a
   serializing proxy and blow the hook timeout). Record the owner's choice and
   pass it as `GATE_MODEL` in the next step.
7. **Add the Python dependencies (guarded self-edit).** With your file tools,
   add the subpackage to the project's runtime dependencies so the running
   daemon can import the hook, then sync:
   - Ensure `pyproject.toml` depends on `chief-obsidian-memory` (it ships as an
     editable path source under `[tool.uv.sources]`). If it is only in the dev
     group, add it to `[project.dependencies]` so production runs load it.
   - Run `uv sync` with the `shell` tool to install the index stack.
8. **Write the config, deterministically.** Run
   `VAULT_PATH="<abs vault path>" WRITABLE_PATHS="<comma-sep dirs or empty>"
   GATE_MODEL="<model from step 6, or omit for the default>"
   bash packages/obsidian-memory/install.sh` with the `shell` tool. It copies
   the skill and sets `obsidian_memory.vault_paths` + `.writable_paths` via
   `chief.config_apply`, seeds the `memory-relevance` classifier definition
   into `classifiers/` (never overwriting an existing one) with its `model:`
   pinned to `GATE_MODEL`, and records the install in `data/installed.yaml` via
   `chief.registry_apply`. It aborts before any of that if this Python cannot
   load `sqlite-vec` (see the trade-offs above). Tune
   `obsidian_memory.ambient_n` (recall cadence), `.top_k` (candidates fetched,
   and so gate calls per firing — half the slots are reserved for literal
   matches, so keep it even and at least 4),
   `.window` (transcript messages the gate sees), `.include`/`.exclude`, and
   `.injection_cap_tokens` with
   `uv run python -m chief.config_apply obsidian_memory.<key>=<value>` if the
   owner wants non-defaults — never append blocks to config.yaml by hand.
   The gate's *prompt* is not config: edit `classifiers/memory-relevance.md`
   directly (and its `model:` line to change the gate model after install).
9. **Port an existing memory store (best-effort, if present).** If a `memory`
   (or similar markdown-notes) package is installed, offer to copy its notes
   into the vault so nothing is lost. The competing package stays installed and
   usable — do not remove or modify it; the owner picks which to keep. Skip this
   step entirely if no such package exists.
10. **Build and verify.** `restart` to bring the config, deps, and hook live.
   Then build the first index and confirm recall:
   - `uv run chief-memory reindex --vault "<abs vault path>"` — seeds the index
     and reports the chunk count. (The first run downloads the embedding model.)
     A one-time step: from here on every search sweeps first, so new, edited,
     and deleted notes are picked up automatically — `reindex` is recovery-only.
   - `uv run chief-memory search "<something in a note>" --vault "<path>"` —
     confirm the right note path comes back, tagged `[sem]`/`[kw]`/`[both]`.
   - `uv run chief-memory grep "<a rare proper noun in the vault>" --vault
     "<path>"` — confirm the literal half. This is the case semantic-only
     recall used to miss, so it is worth checking explicitly.
   - `uv run chief-memory related "<topic>" --vault "<path>"` and
     `uv run chief-memory links "<note>" --vault "<path>"` — confirm the
     wikilink neighbourhood.
   - Text chief a few times as the owner; on the cadence turn it should surface
     a relevant note in its context. Nothing surfaces on a non-owner turn.

## Upgrading from the chromadb index

Releases before the hybrid store kept a chromadb index in the same directory.
The new code never opens it: the first search builds `vault_<hash>.db` beside
it, so recall keeps working with no step at all. The old files are dead weight:
`chroma.sqlite3` and the UUID-named directories under
`data/hooks/obsidian-memory/index/` (the hook and the CLI share it). Delete
them to reclaim disk; nothing reads them. `uv run chief-memory reindex` builds
the new store eagerly, so the first ambient firing does not pay for the build.
