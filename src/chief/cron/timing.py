"""Pure schedule timing: next-fire computation and quiet-hours deferral.

A spec is either standard 5-field cron or ``@every <seconds>`` for intervals
(seconds granularity keeps tests fast and covers "every N minutes" errands).
"""

from datetime import UTC, datetime, time, timedelta

from croniter import croniter

QuietHours = tuple[time, time]


def parse_quiet_hours(raw: str) -> QuietHours | None:
    """Parse quiet hours written as ``HH:MM-HH:MM``.

    Args:
        raw: The text to parse; empty means no quiet hours.

    Returns:
        The window's start and end, or None for no quiet hours.
    """
    if not raw:
        return None
    start_raw, end_raw = raw.split("-")
    return time.fromisoformat(start_raw), time.fromisoformat(end_raw)


def next_fire(spec: str, after: datetime, quiet: QuietHours | None) -> datetime:
    """Compute when a schedule fires next, deferred out of the quiet window.

    Args:
        spec: A 5-field cron spec or ``@every <seconds>``.
        after: The time to count from.
        quiet: Quiet hours to defer out of; None for none.

    Returns:
        The next fire time.
    """
    if spec.startswith("@every "):
        fire = after + timedelta(seconds=float(spec.removeprefix("@every ")))
    else:
        fire = croniter(spec, after).get_next(datetime)
    return defer_quiet(fire, quiet)


def validate_spec(spec: str) -> None:
    """Check that a spec can actually be scheduled.

    Args:
        spec: A 5-field cron spec or ``@every <seconds>``.

    Raises:
        ValueError: If the spec cannot be parsed.
    """
    # Creation is the only place a spec is checked before it reaches the loop,
    # so an unparsable one persisted here would raise on every tick forever.
    try:
        next_fire(spec, utcnow(), None)
    except Exception as exc:  # croniter raises its own family of errors
        raise ValueError(f"bad schedule spec {spec!r}") from exc


def defer_quiet(fire: datetime, quiet: QuietHours | None) -> datetime:
    """Push a fire time inside the quiet window to the window's end.

    Args:
        fire: The fire time.
        quiet: The quiet window; None for none.

    Returns:
        ``fire``, or the window's end if it falls inside it.
    """
    if quiet is None:
        return fire
    start, end = quiet
    moment = fire.timetz().replace(tzinfo=None)
    if start <= end:
        inside = start <= moment < end
        end_day = fire
    else:  # overnight window, e.g. 23:00-08:00
        inside = moment >= start or moment < end
        end_day = fire + timedelta(days=1) if moment >= start else fire
    if not inside:
        return fire
    return end_day.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)


def utcnow() -> datetime:
    """Return the current time in UTC."""
    return datetime.now(UTC)
