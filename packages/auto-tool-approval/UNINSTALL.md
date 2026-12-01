# Uninstalling auto-tool-approval

1. `uv run python -m chief.registry_apply auto-tool-approval --remove`, so the
   boot loader stops registering its hook and commands.
2. Optionally delete `classifiers/tool-approval.md` and the mode file at
   `data/hooks/auto-tool-approval/`. Keep the classifier if the owner edited it.
3. Delete this `UNINSTALL.md` — its absence signals the uninstall completed.
4. `restart`. Every thread is back to approval cards.
