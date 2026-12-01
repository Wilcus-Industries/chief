"""The sampling policy: which effort and temperature each model call sends.

It wraps the routed provider (:func:`chief.provider.factory.build_provider`),
so every caller goes through it. Effort, first match wins: an alias's
``effort: off`` never sends one; then the level the caller asked for (a
thread's ``/effort``, where ``off`` sends none); then the alias's own level;
then ``medium``. Background calls (compaction, classifiers, the screen) ask
for none. The temperature is sent unless the alias has ``temperature: off`` or
its backend is the anthropic kind, which never sends one.

A setting a provider rejects is retried within the same call, before anything
was yielded: a refused level falls back to ``medium``; a refused ``medium``
drops effort and turns it off for that model, here and in config.yaml, as a
refused temperature does. A refusal is a 400 whose error message names the
setting; an echoed model id (``phi-4-reasoning``) and OpenRouter's
``metadata.raw`` are not read. What changed rides out on the final
:class:`~chief.provider.base.Completion`.
"""

import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Set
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
#: The thread effort word that clears its level back to the model's own.
DEFAULT = "default"
_EFFORT = "effort"
_TEMPERATURE = "temperature"
#: Appended to a refused request the policy could not act on.
HINT = (
    "if this model rejects effort or temperature, set effort: off / "
    "temperature: off on its alias in config.yaml"
)
# Both backends raise "<Name> HTTP <status>: <body>" for a refused request.
_BAD_REQUEST = re.compile(r"\bHTTP 400: (.*)", re.DOTALL)
_NAMES_TEMPERATURE = re.compile(r"\btemperature\b", re.IGNORECASE)
_NAMES_EFFORT = re.compile(
    r"\b(?:reasoning_effort|output_config|effort|reasoning)\b", re.IGNORECASE
)

#: Saves ``<setting>: off`` for a model in config.yaml, given the model, the
#: setting and its alias before the change; True once the file says so.
TurnOff = Callable[[str, str, AliasSpec], bool]


class SamplingPolicy:
    """A provider that picks each call's effort and temperature (module doc)."""

    def __init__(
        self,
        inner: Provider,
        aliases: dict[str, AliasSpec],
        turn_off: TurnOff,
        no_temperature: Set[str] = frozenset(),
    ) -> None:
        """Wrap a provider.

        Args:
            inner: The provider each call goes to.
            aliases: Each model's alias settings. A learned refusal is written
                into it, so whoever shares it (``/effort``) sees it too.
            turn_off: Saves a learned refusal to config.yaml.
            no_temperature: Backends that never send a temperature (the
                anthropic kind), so none of their 400s refuses one.
        """
        self._inner = inner
        self._aliases = aliases
        self._turn_off = turn_off
        self._no_temperature = no_temperature
        # Whether config.yaml took each (model, setting) learned off.
        self._saved: dict[tuple[str, str], bool] = {}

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
        alias = self._alias(model)
        requested = sampling.effort or alias.effort or MEDIUM
        chosen = None if OFF in (alias.effort, requested.lower()) else requested
        temperature = alias.temperature and alias.backend not in self._no_temperature
        sent = Sampling(chosen, sampling.temperature and temperature)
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
        refused = _refused(error, sent, self._alias(model).model)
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
        key = (model, setting)
        if key not in self._saved:  # else a call beside this one already did
            alias = self._alias(model)
            if setting == _EFFORT:
                self._aliases[model] = replace(alias, effort=OFF)
            else:
                self._aliases[model] = replace(alias, temperature=False)
            logger.warning("%s refused %s; turning it off: %s", model, setting, error)
            self._saved[key] = self._turn_off(model, setting, alias)
        if self._saved[key]:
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
            alias = self._alias(model)
            if alias.effort == chosen:
                # The alias's own level: later calls go to medium straight away.
                self._aliases[model] = replace(alias, effort=MEDIUM)
        if not notes:
            return completion
        return replace(completion, notes=tuple(notes), rejected_effort=rejected)

    def _alias(self, model: str) -> AliasSpec:
        """``model``'s alias; an unaliased model is the default backend's own."""
        return self._aliases.get(model) or AliasSpec(backend="default", model=model)


def _refused(error: ProviderError, sent: Sampling, model_id: str) -> str | None:
    """Name the setting this call sent that a 400's error message names, if any.

    ``model_id`` is the id the provider saw (never the alias name, which it did
    not); a message echoing it (``phi-4-reasoning`` is not a valid model ID)
    does not name a setting.
    """
    match = _BAD_REQUEST.search(str(error))
    if match is None:
        return None
    ids = {model_id, model_id.rsplit("/", 1)[-1]}
    echoed = "|".join(map(re.escape, sorted(ids, key=len, reverse=True)))
    message = re.sub(rf"\b(?:{echoed})\b", " ", _message(match.group(1)), flags=re.I)
    # Temperature first: "temperature is not supported with reasoning" refuses
    # the temperature, and dropping it costs the least.
    if sent.temperature and _NAMES_TEMPERATURE.search(message):
        return _TEMPERATURE
    if sent.effort is not None and _NAMES_EFFORT.search(message):
        return _EFFORT
    return None


def _message(body: str) -> str:
    """The message an error body carries; all of it when it is not JSON.

    ``error.message``, a top-level ``message`` or a string ``error``: never
    OpenRouter's ``metadata.raw`` or the rest of the body.
    """
    try:
        parsed = json.loads(body)
    except ValueError:
        return body
    error = parsed.get("error", parsed) if isinstance(parsed, dict) else parsed
    if isinstance(error, dict):
        error = error.get("message")
    return error if isinstance(error, str) else ""
