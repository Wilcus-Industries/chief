"""Assemble the LLM provider from config: one backend or a routed set."""

from datetime import date
from pathlib import Path

from chief.config import AliasSpec, BackendSpec, Config, turn_off
from chief.provider.anthropic import AnthropicProvider
from chief.provider.base import Provider
from chief.provider.openrouter import OpenRouterProvider
from chief.provider.router import RouterProvider
from chief.provider.sampling import SamplingPolicy


def build_provider(
    config: Config,
    config_path: Path = Path("config.yaml"),
    aliases: dict[str, AliasSpec] | None = None,
) -> Provider:
    """Build the LLM provider from ``config``, behind the sampling policy.

    Calls go to a ``RouterProvider`` over the named backends when any are
    configured, else to the single legacy OpenRouter/default backend. Each
    backend is an ``OpenRouterProvider`` (``kind: openai``, any
    OpenAI-compatible endpoint) or an ``AnthropicProvider`` (``kind:
    anthropic``), with its own base_url + key.

    Args:
        config: Daemon config holding the backends, aliases and keys.
        config_path: Where a setting a provider refuses is turned off.
        aliases: The live alias table the policy learns into; a copy of
            ``config.provider_aliases`` when omitted.

    Returns:
        The provider to run turns on.

    Raises:
        ValueError: At boot, if an alias names a backend that was never assembled.
    """
    table = dict(config.provider_aliases) if aliases is None else aliases

    def save_off(model: str, setting: str, alias: AliasSpec) -> bool:
        return turn_off(
            config_path, model, setting, alias.backend, alias.model, date.today()
        )

    anthropic = {
        name
        for name, spec in config.provider_backends.items()
        if spec.kind == "anthropic"
    }
    return SamplingPolicy(_routed(config), table, save_off, anthropic)


def _routed(config: Config) -> Provider:
    backends = {
        name: _backend(spec, config.temperature)
        for name, spec in config.provider_backends.items()
    }
    default = backends.get("default") or OpenRouterProvider(
        config.openrouter_api_key,
        temperature=config.temperature,
        base_url=config.provider_base_url,
    )
    if not config.provider_backends and not config.provider_aliases:
        return default
    backends.setdefault("default", default)
    aliases: dict[str, tuple[str, str]] = {}
    for name, alias in config.provider_aliases.items():
        if alias.backend not in backends:
            raise ValueError(
                f"provider alias '{name}' names unknown backend '{alias.backend}'"
            )
        aliases[name] = (alias.backend, alias.model)
    return RouterProvider(default=default, backends=backends, aliases=aliases)


def _backend(spec: BackendSpec, temperature: float) -> Provider:
    if spec.kind == "anthropic":
        return AnthropicProvider(spec.api_key, base_url=spec.base_url)
    return OpenRouterProvider(
        spec.api_key, temperature=temperature, base_url=spec.base_url
    )
