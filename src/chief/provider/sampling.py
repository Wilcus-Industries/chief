"""The sampling policy: which effort and temperature each model call sends.

It wraps the routed provider (:func:`chief.provider.factory.build_provider`),
so every caller goes through it. Effort, first match wins: an alias's
``effort: off`` never sends one; then the level the caller asked for (a
thread's ``/effort``); then the alias's own level; then ``medium``. Background
calls (compaction, classifiers, the screen) ask for none. The temperature is
sent unless the alias has ``temperature: off``.

A setting a provider rejects is retried within the same call, before anything
was yielded: a refused level falls back to ``medium``; a refused ``medium``
drops effort and turns it off for that model, here and in config.yaml, as a
refused temperature does. What changed rides out on the final
:class:`~chief.provider.base.Completion`.
"""

import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

from chief.config import OFF, AliasSpec
from chief.provider.base import (
    DEFAULT_SAMPLING,
    Completion,
    Provider,
    ProviderError,
    ProviderEvent,
    Sampling,
    ToolSpec,
)

logger = logging.getLogger(__name__)

MEDIUM = "medium"
_EFFORT = "effort"
_TEMPERATURE = "temperature"
#: Appended to a refused request the policy could not act on.
HINT = (
    "if this model rejects effort or temperature, set effort: off / "
    "temperature: off on its alias in config.yaml"
)
# Both backends raise "<Name> HTTP <status>: <body>" for a refused request.
_BAD_REQUEST = re.compile(r"\bHTTP 400: (.*)", re.DOTALL)

#: Saves ``<setting>: off`` for a model in config.yaml, given the model, the
#: setting and its alias before the change; True once the file says so.
TurnOff = Callable[[str, str, AliasSpec], bool]


class SamplingPolicy:
    """A provider that picks each call's effort and temperature (module doc)."""

    def __init__(
        self, inner: Provider, aliases: dict[str, AliasSpec], turn_off: TurnOff
    ) -> None:
        """Wrap a provider.

        Args:
            inner: The provider each call goes to.
            aliases: Each model's alias settings. A learned refusal is written
                into it, so whoever shares it (``/effort``) sees it too.
            turn_off: Saves a learned refusal to config.yaml.
        """
        self._inner = inner
        self._aliases = aliases
        self._turn_off = turn_off

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[ProviderEvent]:
        """Stream one call, retrying a refused setting before any output.

        Args:
            model: Model name the caller uses.
            messages: Transcript in the OpenAI dict shape.
            tools: Tools the model may call.
            sampling: ``effort`` is the level the caller asks for (None: the
                model's default); ``temperature`` False never sends it.
        """
        alias = self._aliases.get(model)
        configured = alias.effort if alias else None
        chosen = None if configured == OFF else sampling.effort or configured or MEDIUM
        sent = Sampling(
            chosen, sampling.temperature and (not alias or alias.temperature)
        )
        notes: list[str] = []
        while True:
            yielded = False
            try:
                async for event in self._inner.stream(
                    model=model, messages=messages, tools=tools, sampling=sent
                ):
                    if isinstance(event, Completion):
                        event = self._settle(event, model, chosen, sent, notes)
                    yielded = True
                    yield event
                return
            except ProviderError as error:
                if yielded:
                    raise
                sent = self._fallback(model, error, sent, notes)

    def _fallback(
        self, model: str, error: ProviderError, sent: Sampling, notes: list[str]
    ) -> Sampling:
        """Return what to send after ``error``; re-raise it when no retry helps."""
        refused = _refused(error, sent)
        if refused == _TEMPERATURE:
            notes.append(self._learn(model, _TEMPERATURE, error))
            return replace(sent, temperature=False)
        if refused == _EFFORT and sent.effort != MEDIUM:
            logger.info("%s refused effort %s; retrying at medium", model, sent.effort)
            return replace(sent, effort=MEDIUM)
        if refused == _EFFORT:
            notes.append(self._learn(model, _EFFORT, error))
            return replace(sent, effort=None)
        if _BAD_REQUEST.search(str(error)):
            raise ProviderError(f"{error} — {HINT}") from error
        raise error

    def _learn(self, model: str, setting: str, error: ProviderError) -> str:
        """Turn ``setting`` off for ``model``, here and in config; return the note."""
        alias = self._aliases.get(model) or AliasSpec(backend="default", model=model)
        if setting == _EFFORT:
            self._aliases[model] = replace(alias, effort=OFF)
        else:
            self._aliases[model] = replace(alias, temperature=False)
        # Unchanged: a call in flight beside this one learned it and saved it.
        saved = self._aliases[model] == alias
        if not saved:
            logger.warning("%s refused %s; turning it off: %s", model, setting, error)
            saved = self._turn_off(model, setting, alias)
        if saved:
            return f"{model} doesn't take {setting}; turned it off in config.yaml"
        return (
            f"{model} doesn't take {setting}; turned it off until restart "
            "(config.yaml could not be saved, see the log)"
        )

    def _settle(
        self,
        completion: Completion,
        model: str,
        chosen: str | None,
        sent: Sampling,
        notes: list[str],
    ) -> Completion:
        """Put what this call changed on its final event."""
        rejected = None
        if chosen not in (None, MEDIUM) and sent.effort == MEDIUM:
            rejected = chosen
            notes.append(f"{model} rejected {chosen}; using medium")
            alias = self._aliases.get(model)
            if alias is not None and alias.effort == chosen:
                # The alias's own level: later calls go to medium straight away.
                self._aliases[model] = replace(alias, effort=MEDIUM)
        if not notes:
            return completion
        return replace(completion, notes=tuple(notes), rejected_effort=rejected)


def _refused(error: ProviderError, sent: Sampling) -> str | None:
    """Name the setting this call sent that a 400 refused, if it names one."""
    match = _BAD_REQUEST.search(str(error))
    if match is None:
        return None
    body = match.group(1).lower()
    # Temperature first: "temperature is not supported with reasoning" refuses
    # the temperature, and dropping it costs the least.
    if sent.temperature and _TEMPERATURE in body:
        return _TEMPERATURE
    if sent.effort is not None and (_EFFORT in body or "reasoning" in body):
        return _EFFORT
    return None
