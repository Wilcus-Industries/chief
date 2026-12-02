# Installing auto-tool-approval

Adds an owner-toggled **auto mode**: while it is on, a classifier decides each
tool call that would otherwise raise an approval card — and re-judges calls the
owner "always"-approved — answering ALLOW or DENY instead of asking. `never`,
`read_only` tools, and core's login tools are untouched. Off by default.

1. Run `bash packages/auto-tool-approval/install.sh` with the `shell` tool. It
   copies `classifiers/tool-approval.md` (never over an existing one) and
   records the install.
2. Optional: set a `models.approval` entry in `config.yaml` for the fallback
   model the judge uses when TypeSafe is unavailable. Without it the judge
   uses `models.default_classifier`.
3. `restart`.
4. Tell the owner the commands:
   - `/auto-mode [on|off] [override]` — the global default. `override` also
     clears every per-session setting.
   - `/auto-mode-this-session [on|off|clear]` — this thread only; beats global.

The owner overrules a denial by saying so in chat ("i approve"): the judge
reads the owner's recent messages and treats an owner approval as final.
