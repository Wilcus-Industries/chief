"""HookContext: the entire surface a package hook may touch.

A hook is handed exactly this — its provider, the model roster, its own sliced
config, a private data dir, a package-scoped logger, the budget, and the
classifier primitive. There is deliberately no access to sessions, the gate, or
the self-edit pipeline: hooks contribute per-turn context and observe finished
turns, they do not steer the daemon.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chief.budget import Budget
from chief.classifiers import Classifier
from chief.provider.base import Provider, Usage


@dataclass(frozen=True)
class TurnResult:
    """Outcome of one full turn: final assistant text plus summed usage.

    Attributes:
        text: The final assistant text.
        usage: Usage summed over the turn's model calls.
        notice: Out-of-band owner message (e.g. a budget warning) the adapter
            should deliver after the reply.
        last_prompt_tokens: The last model call's reported prompt size: what
            the provider actually counted for the transcript it was sent plus
            the system prompt and tool specs (``usage`` sums every tool-loop
            call, and completion tokens include reasoning the transcript
            never keeps).
        silent: The model ended the turn with ``end_turn_silent``: there is
            no reply to send.
        notes: What the turn's model calls found a provider refusing
            (``Completion.notes``), for the owner.
        rejected_effort: An effort level a provider refused during the turn.
    """

    text: str
    usage: Usage = Usage()
    notice: str | None = None
    last_prompt_tokens: int = 0
    silent: bool = False
    notes: tuple[str, ...] = ()
    rejected_effort: str | None = None


@dataclass(frozen=True)
class HookContext:
    """Immutable per-package handle passed to a package's ``register``.

    ``classifier`` is the same primitive monitors use. A package that needs a
    categorical judgement calls it rather than hand-rolling a ``provider``
    completion: it gets label validation, retries, and — the point — a prompt
    the owner can edit as a markdown file in the classifiers dir instead of a
    string constant buried in package code.
    """

    provider: Provider
    models: Mapping[str, str]
    config: Mapping[str, Any]
    data_dir: Path
    logger: logging.Logger
    budget: Budget
    classifier: Classifier


@dataclass(frozen=True)
class TurnContext:
    """What a context hook sees about the turn it is contributing to.

    Built once per turn and passed to every ``pre_turn``/``session_start``
    hook. ``messages`` is the recent transcript *before* the incoming user
    turn is appended, so a hook can judge relevance against the conversation
    so far — as a model is sent it (``provider.base.for_model``): user and tool
    content lead with their arrival stamp, while ``user_text`` is the incoming
    text as written. ``sender`` is the inbound message's origin (``"owner"``,
    ``"system"`` for monitor/cron wakes, or a stranger id) — hooks that touch
    private data gate on it. ``channel`` is None for wakes without a channel.
    """

    user_text: str
    messages: list[dict[str, Any]]
    sender: str
    thread_key: str
    channel: str | None
