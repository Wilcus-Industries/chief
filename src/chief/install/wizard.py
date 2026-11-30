"""The first-run wizard: password, OpenRouter + TypeSafe keys, budget, updates.

Idempotent on re-runs — existing state is kept, never destroyed. Secrets are
one file each under ``secrets/`` (the same files ``chief.config`` reads); the
budget cap and the update schedule are written into ``config.yaml`` in place.
Every side effect is injectable so the wizard tests without a TTY or network.
The steps themselves live in :mod:`.wizard_steps`.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx

from chief.install import wizard_steps
from chief.install.wizard_io import (
    KEY_STATUS_URL,
    MIN_PASSWORD_LENGTH,
    KeyValidator,
    WizardIO,
)

__all__ = ["MIN_PASSWORD_LENGTH", "WizardIO", "WizardResult", "run_wizard"]


def _validate_openrouter_key(key: str) -> str | None:
    """Check a key with one real key-status call against OpenRouter.

    Args:
        key: The OpenRouter API key.

    Returns:
        An error message, or ``None`` when the key works.
    """
    try:
        response = httpx.get(
            KEY_STATUS_URL, headers={"Authorization": f"Bearer {key}"}, timeout=10
        )
    except httpx.HTTPError as exc:
        return f"could not reach OpenRouter ({exc})"
    return None if response.status_code == 200 else "OpenRouter rejected the key"


@dataclass(frozen=True)
class WizardResult:
    """What each step did: ``set`` / ``kept`` / ``skipped``.

    Attributes:
        password: Outcome of the owner-password step.
        model_auth: Outcome of the OpenRouter-key step.
        screen: Outcome of the TypeSafe-key step.
        budget: Outcome of the budget-cap step.
        auto_update: Outcome of the update-schedule step.
    """

    password: str
    model_auth: str
    screen: str
    budget: str
    auto_update: str


def run_wizard(
    *,
    secrets_dir: Path,
    config_path: Path,
    io: WizardIO,
    interactive: bool,
    env: Mapping[str, str],
    validate: KeyValidator = _validate_openrouter_key,
) -> WizardResult:
    """Run the five wizard steps in order.

    Headless installs drive them via ``CHIEF_OWNER_PASSWORD``,
    ``CHIEF_OPENROUTER_KEY``, ``CHIEF_TYPESAFE_KEY``, ``CHIEF_BUDGET_CAP`` and
    ``CHIEF_UPDATE_SCHEDULE``.

    Args:
        secrets_dir: Directory holding secrets.
        config_path: The config file to edit in place.
        io: The wizard's terminal surface.
        interactive: Whether a human can be prompted.
        env: Environment carrying the headless variables.
        validate: Checks an OpenRouter key.

    Returns:
        What each step did.
    """
    return WizardResult(
        password=wizard_steps.password_step(
            secrets_dir, io, interactive=interactive, env=env
        ),
        model_auth=wizard_steps.key_step(
            secrets_dir, io, interactive=interactive, env=env, validate=validate
        ),
        screen=wizard_steps.typesafe_step(
            secrets_dir, io, interactive=interactive, env=env
        ),
        budget=wizard_steps.budget_step(
            config_path, io, interactive=interactive, env=env
        ),
        auto_update=wizard_steps.update_step(
            config_path, io, interactive=interactive, env=env
        ),
    )
