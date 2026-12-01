"""Budget checks around a turn: the over-budget refusal and the post-turn settle.

Kept out of :mod:`chief.agent.session` so the session stays under the file-length
cap; both are pure functions over just the pieces they need.
"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from chief.budget import Budget, BudgetState, BudgetStatus
from chief.hooks.context import TurnResult
from chief.provider.base import Usage

Commit = Callable[[list[dict[str, Any]]], Awaitable[None]]


async def refuse_over_budget(
    commit: Commit, user: dict[str, Any], status: BudgetStatus
) -> TurnResult:
    """Record the owner's message and a refusal, for a spent budget.

    Used when no downgrade model is configured; the turn never reaches the
    provider.

    Args:
        commit: Persists messages to the transcript.
        user: The owner's message, already built and stamped like any turn's.
        status: The exhausted budget status, quoted in the refusal.

    Returns:
        The refusal as a turn result.
    """
    text = (
        f"budget exhausted (${status.spent:.2f} of ${status.cap:.2f} this "
        "cycle) and no downgrade model is configured; not running this turn"
    )
    await commit([user, {"role": "assistant", "content": text}])
    return TurnResult(text=text)


#: The reply when the budget runs out mid-turn before the model said anything.
BUDGET_STOP_TEXT = "stopped: the budget ran out mid-task"


class SpendStop:
    """Ends a turn's tool loop once the turn alone spends what the cycle had left.

    The budget is otherwise checked only between turns, so one long tool chain
    could run far past the cap. A turn already on the downgrade model (the
    budget was spent before it began) is left to finish.
    """

    def __init__(self, status: BudgetStatus | None) -> None:
        """Start counting against ``status``.

        Args:
            status: The budget before the turn; None or no cap never stops.
        """
        self._left: float | None = None
        if status and status.cap > 0 and status.state is not BudgetState.EXHAUSTED:
            self._left = status.cap - status.spent
        self._spent = 0.0

    async def on_usage(self, usage: Usage) -> None:
        """Count one model call's cost."""
        self._spent += usage.cost

    def stop(self) -> bool:
        """Whether the turn has spent the rest of the budget."""
        return self._left is not None and self._spent >= self._left


async def settle_budget(
    budget: Budget | None,
    thread_key: str,
    result: TurnResult,
    before: BudgetStatus | None,
) -> TurnResult:
    """Record the turn's cost and attach a threshold-crossing notice, if any.

    Args:
        budget: Spend budget; None skips recording.
        thread_key: Thread the cost is charged to.
        result: The finished turn.
        before: Budget status before the turn; None skips recording.

    Returns:
        ``result``, with a notice when the turn crossed a budget threshold.
    """
    if budget is None or before is None:
        return result
    await budget.record(thread_key, result.usage.cost)
    after = await budget.status()
    if after.state is not before.state and after.state is not BudgetState.OK:
        notice = (
            f"[budget {after.state.value}: ${after.spent:.2f} of "
            f"${after.cap:.2f} spent this cycle]"
        )
        return replace(result, notice=notice)
    return result
