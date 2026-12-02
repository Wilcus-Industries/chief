#!/usr/bin/env bash
# Deterministic install for auto-tool-approval: seed the classifier definition
# and record the install. Paths are relative to the repo root.
set -euo pipefail

# The judge is a core classifier, so its definition lives in classifiers/.
# Never overwrite: the owner tunes this prompt in place, and a re-install must
# not silently revert their edits.
mkdir -p classifiers
if [ ! -f classifiers/tool-approval.md ]; then
  cp packages/auto-tool-approval/classifiers/tool-approval.md \
    classifiers/tool-approval.md
fi

uv run python -m chief.registry_apply auto-tool-approval --source bundled
