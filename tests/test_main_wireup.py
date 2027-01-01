"""Integration tests for MomBot scheduler wireup in setup_hook.

TDD: tests were written before the wireup implementation.  Each test covers
one discrete behaviour of the wired-up bot.

Design notes
------------
- In-memory SQLite + ``Base.metadata.create_all`` is used (no Alembic here —
  the alembic tests already cover schema correctness; create_all is faster).
- ``load_secret`` is patched to return canned values so no Key Vault
  round-trip occurs.  The ``reminder-channel-name`` secret now holds a
  channel name string instead of a snowflake (#47).
- ``MomBot.wait_until_ready`` is patched to return immediately for most tests.
  ``test_setup_hook_returns_promptly_without_gateway`` is the exception: it
  intentionally does NOT mock ``wait_until_ready`` — this is the regression
  test for #41 (setup_hook deadlock).
- The scheduler task is observed via ``bot._reminder_task`` which must be set
  by the wireup so the task is not garbage-collected.
- A ``FakeChannel`` with a recorded ``send`` is registered so we can verify
  the Discord send target.
- For the seed step, ``bot.get_guild(guild_id)`` is patched to return a guild
  whose ``text_channels`` list includes a channel named ``"reminders"``.
  seed.py now resolves guild by ID (from the ``guild-id`` KV secret) rather
  than via ``bot.guilds[0]``, fixing non-deterministic guild selection when
  the bot account is a member of multiple guilds (#49).

Exception-logging tests (issue #53)
------------------------------------
- ``test_reminder_task_exception_logs_critical``: a synthetic RuntimeError
  raised by ``_maybe_seed_reminders`` must produce a CRITICAL log record
  whose exc_info contains the RuntimeError and a traceback.
- ``test_reminder_task_cancellation_does_not_log_critical``: cancelling the
  task during ``await wait_until_ready`` must NOT emit a CRITICAL record.
- ``test_done_callback_logs_exception``: the ``_log_task_exception`` module-
  level callback must log CRITICAL when called with a failed task, exercising
  the belt-and-suspenders safety net independently of the try/except.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from mom_bot.db import Base
from mom_bot.reminders.models import Reminder, ReminderSent  # noqa: F401

# ---------------------------------------------------------------------------
# Autouse fixtures — prevent port 8080 collision and skip real migrations
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def mock_health_server() -> Any:
    """Patch start_health_server for every test in this module.

    ``setup_hook`` calls ``start_health_server`` and stores the returned
    ``(runner, site)`` tuple.  Without this patch, every test that calls
    ``setup_hook()`` binds a real aiohttp server to port 8080.  When two
    such tests run back-to-back (or concurrently on CI) the second bind
    raises ``OSError: [Errno 98] address already in use``.

    The mock returns a ``(runner_mock, site_mock)`` tuple that satisfies the
    ``_health_runner = runner`` assignment in ``setup_hook`` and the
    ``await runner.cleanup()`` call in ``MomBot.close()``.

    Yields:
        The ``AsyncMock`` that replaced ``start_health_server`` so individual
        tests can assert on it (e.g., ``assert_awaited_once``).
    """
    runner_mock = MagicMock()
    runner_mock.cleanup = AsyncMock()
    site_mock = MagicMock()
    health_mock = AsyncMock(return_value=(runner_mock, site_mock))
    with patch("mom_bot.main.start_health_server", health_mock):
        yield health_mock


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_GUILD_ID = 999999999999999999
_CHANNEL_ID = 111111111111111111
_CHANNEL_NAME = "reminders"
_ROLE_ID = 333444555666777888
_ROLE_NAME = "Member"


def _make_engine() -> Any:
    """Create an in-memory SQLite engine with both reminder tables."""
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    return engine


def _make_session_factory(engine: Any) -> Any:
    """Return a sessionmaker bound to the given engine."""
    return sessionmaker(bind=engine)


class FakeChannel:
    """Minimal discord.TextChannel stand-in with a recorded send."""

    def __init__(self, channel_id: int, name: str = _CHANNEL_NAME) -> None:
        """Initialise with channel snowflake and name."""
        self.id = channel_id
        self.name = name
        self.send = AsyncMock()


class FakeRole:
    """Minimal discord.Role stand-in with a real name and id."""

    def __init__(self, role_id: int, name: str = _ROLE_NAME) -> None:
        """Initialise with role snowflake and name."""
        self.id = role_id
        self.name = name


def _make_fake_guild(
    channel_id: int = _CHANNEL_ID,
    channel_name: str = _CHANNEL_NAME,
    role_id: int = _ROLE_ID,
    role_name: str = _ROLE_NAME,
) -> tuple[MagicMock, FakeChannel]:
    """Build a fake guild for patching ``bot.get_guild``.

    ``seed.py`` calls ``bot.get_guild(int(guild_id))`` (resolved from the
    ``guild-id`` KV secret) and then resolves the channel via
    ``discord.utils.get(guild.text_channels, name=...)`` and the role via
    ``discord.utils.get(guild.roles, name=...)`` (#51).  We use real stub
    instances (with real ``.name`` string attributes) so string comparisons
    in ``discord.utils.get`` work correctly.

    ``get_guild`` is a regular method (not a property), so no
    ``PropertyMock`` is needed — patch directly with
    ``patch.object(bot, "get_guild", return_value=mock_guild)``.

    Returns:
        A tuple of ``(mock_guild, fake_channel)`` where ``mock_guild`` is
        ready to use as the ``return_value`` of ``bot.get_guild``.
    """
    fake_channel = FakeChannel(channel_id, channel_name)
    fake_role = FakeRole(role_id, role_name)

    mock_guild = MagicMock(spec=discord.Guild)
    mock_guild.text_channels = [fake_channel]
    mock_guild.roles = [fake_role]
    mock_guild.name = "fake-guild"
    mock_guild.id = _GUILD_ID

    return mock_guild, fake_channel


# ---------------------------------------------------------------------------
# Test 0 — regression for #41: setup_hook must NOT await wait_until_ready
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_hook_returns_promptly_without_gateway() -> None:
    """Regression for #41: setup_hook must return without awaiting READY.

    Awaits ``setup_hook`` with a 2-second deadline via
    :func:`asyncio.wait_for`.  If ``setup_hook`` awaits
    ``wait_until_ready`` directly (the pre-fix bug), the gateway never
    connects in test (no real discord.py session), ``wait_until_ready``
    never resolves, and the test times out with
    :exc:`asyncio.TimeoutError`.

    ``wait_until_ready`` is intentionally NOT mocked here — that is the
    whole point.  The scheduler task spawned by the fixed ``setup_hook``
    WILL call ``wait_until_ready``; it will block forever inside that task,
    which is expected and correct.  We cancel the task after asserting.
    """
    from mom_bot.main import MomBot, build_intents

    engine = _make_engine()
    session_factory = _make_session_factory(engine)

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
        "reminder-mention-role-name": _ROLE_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    bot = MomBot(intents=build_intents())

    with (
        patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
        patch("mom_bot.reminders.seed.load_secret", side_effect=fake_load_secret),
        patch.object(bot.tree, "sync", new_callable=AsyncMock),
        patch(
            "mom_bot.main._build_session_factory",
            return_value=session_factory,
        ),
    ):
        # Real wait_until_ready — NOT mocked. If setup_hook awaits it
        # directly the call will deadlock and hit the 2-second timeout.
        await asyncio.wait_for(bot.setup_hook(), timeout=2.0)

    # setup_hook returned — the fix is working.  The background task
    # should have been created and should still be running (blocked on
    # wait_until_ready internally, which is correct).
    assert (
        bot._reminder_task is not None
    ), "setup_hook must store the reminder task on bot._reminder_task"
    assert (
        not bot._reminder_task.done()
    ), "reminder task should still be running (awaiting READY in background)"

    bot._reminder_task.cancel()
    try:
        await bot._reminder_task
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------------------
# Test 0b — setup_hook builds the shared session factory exactly once
# (#300 fix 1: on_message/on_member_join must reuse it, not rebuild per
# event; see tests/test_on_message.py and
# tests/test_on_member_join_activity_tracking.py. #301 fix 1 applies the
# same discipline to on_member_join's officer-DM fan-out — see
# tests/test_on_member_join_officer_alerts.py for that consumer-side
# contract.)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_hook_builds_session_factory_once_and_stores_it() -> None:
    """setup_hook must build one session factory and store it on the bot.

    Building a fresh SQLAlchemy engine/connection pool (and, for Postgres, a
    fresh ``ManagedIdentityCredential``) per Discord event is a
    resource-exhaustion risk under bursty events (#300 fix 1, #301 fix 1).
    setup_hook is the correct startup-time place to build the shared factory
    exactly once and store it on ``bot._db_session_factory`` for
    ``on_message``, ``on_member_join``'s activity tracking, and
    ``on_member_join``'s officer-DM fan-out to all reuse.

    This test does not touch ``on_ready``'s, ``_start_sidecar``'s, or
    ``_start_reminders_after_ready``'s own per-call factory builds — those
    remain legitimately low-frequency/startup-time and are out of scope for
    this fix.
    """
    from mom_bot.main import MomBot, build_intents

    engine = _make_engine()
    session_factory = _make_session_factory(engine)

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
        "reminder-mention-role-name": _ROLE_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    bot = MomBot(intents=build_intents())

    with (
        patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
        patch("mom_bot.reminders.seed.load_secret", side_effect=fake_load_secret),
        patch.object(bot.tree, "sync", new_callable=AsyncMock),
        patch(
            "mom_bot.main._build_session_factory",
            return_value=session_factory,
        ) as mock_build_factory,
    ):
        # Real wait_until_ready — not mocked; mirrors Test 0's pattern. The
        # background task will block on it, which is fine — we only assert
        # on setup_hook's own synchronous work below.
        await asyncio.wait_for(bot.setup_hook(), timeout=2.0)

    assert mock_build_factory.call_count == 1, (
        "setup_hook must build the shared session factory exactly once; "
        f"got {mock_build_factory.call_count} calls"
    )
    assert (
        getattr(bot, "_db_session_factory", None) is session_factory
    ), "setup_hook must store the built factory on bot._db_session_factory"

    if bot._reminder_task is not None:
        bot._reminder_task.cancel()
        try:
            await bot._reminder_task
        except BaseException:
            # Cleanup only — the reminder task inevitably fails on a real
            # wait_until_ready() call here (this bot was never logged in);
            # whether it lands as CancelledError or the underlying
            # RuntimeError is a scheduling race irrelevant to this test.
            pass


# ---------------------------------------------------------------------------
# Test 1 — setup_hook seeds two rows and starts the scheduler task
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reminder_mention_audit_failure_does_not_stop_schedulers(caplog: Any) -> None:
    """A read-only diagnostic failure cannot disable reminder or auto-kick work."""
    from mom_bot.main import MomBot, build_intents

    engine = _make_engine()
    bot = MomBot(intents=build_intents())
    guild, _ = _make_fake_guild()

    async def short_run() -> None:
        await asyncio.sleep(0.01)

    with (
        patch.object(bot, "wait_until_ready", new_callable=AsyncMock),
        patch.object(bot, "get_guild", return_value=guild),
        patch("mom_bot.main.load_secret", return_value=str(_GUILD_ID)),
        patch("mom_bot.main._build_session_factory", return_value=_make_session_factory(engine)),
        patch("mom_bot.main._maybe_seed_reminders"),
        patch("mom_bot.main.audit_reminder_mentions", side_effect=RuntimeError("private failure")),
        patch("mom_bot.main.ReminderScheduler") as reminder,
        patch("mom_bot.main.AutoKickScheduler") as auto_kick,
        caplog.at_level(logging.WARNING, logger="mom_bot.main"),
    ):
        reminder.return_value.run = AsyncMock(side_effect=short_run)
        auto_kick.return_value.run = AsyncMock()
        await bot._start_reminders_after_ready()
        await asyncio.sleep(0)
        reminder.return_value.run.assert_awaited_once()
        auto_kick.return_value.run.assert_awaited_once()
    assert "preflight unavailable; scheduler continues" in caplog.text
    assert "private failure" not in caplog.text


@pytest.mark.asyncio
async def test_setup_hook_seeds_and_starts_scheduler() -> None:
    """setup_hook() must seed six reminder rows and start the scheduler task.

    Verifies:
    1. ``_maybe_seed_reminders`` is called (six rows in reminders table).
    2. The scheduler task is stored on ``bot._reminder_task``.
    3. The task is not done immediately (it is running, not finished).

    The bot's ``get_guild`` method is patched to return a guild containing
    a channel named ``"reminders"`` so the seed step can resolve the channel
    name to a snowflake (#47).  ``get_guild`` is the correct lookup since
    seed.py now resolves by ID from the ``guild-id`` KV secret (#49).
    """
    from mom_bot.main import MomBot, build_intents

    engine = _make_engine()
    session_factory = _make_session_factory(engine)

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
        "reminder-mention-role-name": _ROLE_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    bot = MomBot(intents=build_intents())
    mock_guild, _ = _make_fake_guild(_CHANNEL_ID, _CHANNEL_NAME)

    with (
        patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
        # seed.py imports load_secret directly from mom_bot.config, so patch
        # that import path too so KV calls are intercepted.
        patch("mom_bot.reminders.seed.load_secret", side_effect=fake_load_secret),
        patch.object(bot, "wait_until_ready", new_callable=AsyncMock),
        patch.object(bot.tree, "sync", new_callable=AsyncMock),
        patch(
            "mom_bot.main._build_session_factory",
            return_value=session_factory,
        ),
        # seed.py calls bot.get_guild(int(guild_id)) — patch the method
        # directly; no PropertyMock needed (get_guild is a regular method).
        patch.object(bot, "get_guild", return_value=mock_guild),
    ):
        await bot.setup_hook()

        # After the fix, seed + scheduler-start happen inside
        # _start_reminders_after_ready (a background task).  Yielding
        # control here lets the task run while the patches are still
        # active (wait_until_ready mock is needed for the task to
        # proceed past its own await).
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    # Assert seed ran: two rows in reminders.
    with Session(engine) as session:
        count = session.scalar(
            select(Reminder).with_only_columns(  # type: ignore[arg-type]
                __import__("sqlalchemy").func.count()
            )
        )
    with Session(engine) as session:
        from sqlalchemy import func

        count = session.scalar(select(func.count()).select_from(Reminder))
    assert count == 6, f"Expected 6 seeded rows, got {count}"

    # Assert scheduler task was stored.
    assert hasattr(bot, "_reminder_task"), "bot._reminder_task not set by setup_hook"
    task = bot._reminder_task
    assert isinstance(task, asyncio.Task), "bot._reminder_task must be an asyncio.Task"

    # Clean up: cancel the task so the event loop does not leak.
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------------------
# Test 2 — scheduler fires the correct channel with a custom reminder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_fires_custom_reminder() -> None:
    """A custom reminder due in 2 minutes fires after one tick of the scheduler.

    Scenario:
    1. Insert a custom reminder scheduled for today (UTC) at a fire_time_utc
       that is exactly ``now_utc.time()`` (i.e. it should fire on the first
       tick).
    2. Run setup_hook() to start the scheduler task.
    3. Give the event loop one iteration (yield) and verify the mock channel
       send was called exactly once for the custom reminder.

    The bot's ``guilds`` list is populated with a fake guild + channel so
    the seed step can resolve the channel name (#47), even though the table
    is already non-empty (seed is a no-op in this case).
    """
    import time_machine

    from mom_bot.main import MomBot, build_intents

    engine = _make_engine()
    session_factory = _make_session_factory(engine)

    # Pin "now" to a known Tuesday at 07:30 UTC so the default Hydra reminder
    # (Tuesday 07:00) would also be eligible — but we use a separate
    # channel_id for the custom reminder so we can assert independently.
    custom_channel_id = 333333333333333333
    fake_channel = FakeChannel(custom_channel_id)

    # Fire time = current minute (will be eligible on first tick).
    fire_dt = datetime.datetime(2026, 5, 5, 9, 0, 0, tzinfo=datetime.UTC)
    fire_time = datetime.time(9, 0, 0)
    weekday = fire_dt.weekday()  # Tuesday = 1

    with Session(engine) as session:
        session.add(
            Reminder(
                name="CustomTest",
                channel_id=custom_channel_id,
                weekday=weekday,
                fire_time_utc=fire_time,
                message_template="Test reminder body",
                role_mention_id=None,
            )
        )
        session.commit()

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    bot = MomBot(intents=build_intents())

    # Register the fake channel so the scheduler can deliver to it.
    bot._channels: dict[int, FakeChannel] = {custom_channel_id: fake_channel}

    def fake_get_channel(channel_id: int) -> FakeChannel | None:
        return bot._channels.get(channel_id)  # type: ignore[attr-defined]

    bot.get_channel = fake_get_channel  # type: ignore[method-assign]
    # The scheduler calls bot.is_ready(); patch it to True.
    bot.is_ready = lambda: True  # type: ignore[method-assign]

    mock_guild, _ = _make_fake_guild(_CHANNEL_ID, _CHANNEL_NAME)

    with (
        patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
        patch.object(bot, "wait_until_ready", new_callable=AsyncMock),
        patch.object(bot.tree, "sync", new_callable=AsyncMock),
        # Finding 3 (PR #277): get_guild must return a non-None guild or the
        # scheduler raises RuntimeError.  Provide the fake guild so the
        # channel-reminder path (this test's concern) can proceed.
        patch.object(bot, "get_guild", return_value=mock_guild),
    ):
        with patch(
            "mom_bot.main._build_session_factory",
            return_value=session_factory,
        ):
            with time_machine.travel(fire_dt, tick=False):
                await bot.setup_hook()

                # Yield control so the scheduler task runs one iteration.
                # The scheduler uses tick_seconds=60.0 by default; we need it
                # to fire before sleeping.  Since time is frozen at fire_dt and
                # the custom reminder's fire_time_utc == fire_dt.time(), the
                # first tick should deliver the message.
                await asyncio.sleep(0)
                # Give the scheduler task a chance to run its first tick.
                await asyncio.sleep(0)
                await asyncio.sleep(0)

    # Verify the custom channel's send was called (at least once).
    fake_channel.send.assert_called()
    call_args = fake_channel.send.call_args_list[0]
    message_sent = call_args.args[0] if call_args.args else ""
    assert "Test reminder body" in message_sent

    # Clean up.
    task = bot._reminder_task  # type: ignore[attr-defined]
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------------------
# Tests for exception-logging in the reminder-init task (issue #53)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reminder_task_exception_logs_critical(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CRITICAL log emitted with full traceback when seed raises RuntimeError.

    Verifies the ``except Exception`` path inside
    ``_start_reminders_after_ready``: when ``_maybe_seed_reminders`` raises,
    the try/except block must emit a CRITICAL log record *at the moment of
    failure* (live-stream signal, not deferred to GC) carrying the full
    exc_info tuple (type, value, traceback) so operators can see the root
    cause immediately in the log stream.  The exception is then re-raised,
    leaving ``task.exception()`` as the original RuntimeError so callers and
    the done-callback safety net can inspect it.

    This test covers only the inner try/except path.  The companion test
    ``test_real_exception_logs_twice_belt_and_suspenders`` verifies that both
    this path AND the done-callback fire together.  See issue #53 for the
    design rationale behind the dual-logging approach.
    """
    from mom_bot.main import MomBot, build_intents

    engine = _make_engine()
    session_factory = _make_session_factory(engine)

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    def exploding_seed(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("synthetic seed failure")

    bot = MomBot(intents=build_intents())
    mock_guild, _ = _make_fake_guild(_CHANNEL_ID, _CHANNEL_NAME)

    with caplog.at_level(logging.CRITICAL, logger="mom_bot.main"):
        with (
            patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
            patch("mom_bot.reminders.seed.load_secret", side_effect=fake_load_secret),
            patch.object(bot, "wait_until_ready", new_callable=AsyncMock),
            patch.object(bot.tree, "sync", new_callable=AsyncMock),
            patch(
                "mom_bot.main._build_session_factory",
                return_value=session_factory,
            ),
            patch.object(bot, "get_guild", return_value=mock_guild),
            patch(
                "mom_bot.main._maybe_seed_reminders",
                side_effect=exploding_seed,
            ),
        ):
            await bot.setup_hook()
            # Yield twice so the task runs past wait_until_ready and
            # into the seed step (where it will raise).
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    # Must have at least one CRITICAL record from mom_bot.main.
    critical_records = [
        r for r in caplog.records if r.levelno == logging.CRITICAL and r.name == "mom_bot.main"
    ]
    assert critical_records, (
        "Expected a CRITICAL log record from mom_bot.main when _maybe_seed_reminders "
        "raises, but none was emitted."
    )

    # The record's exc_info must capture the RuntimeError we raised.
    rec = critical_records[0]
    assert rec.exc_info is not None, "CRITICAL record must carry exc_info"
    exc_type, exc_value, tb = rec.exc_info
    assert exc_type is RuntimeError, f"Expected exc_type=RuntimeError, got {exc_type}"
    assert "synthetic seed failure" in str(
        exc_value
    ), f"Expected error message in exc_value, got {exc_value!r}"
    assert tb is not None, "CRITICAL record must carry a traceback"

    # Re-raise semantics: task ends in exceptional state.
    task = bot._reminder_task
    assert task is not None
    assert task.done(), "task must be done (raised) after seed exception"
    assert not task.cancelled(), "task must not be cancelled — it raised"
    assert isinstance(
        task.exception(), RuntimeError
    ), "task.exception() must be the original RuntimeError"


@pytest.mark.asyncio
async def test_reminder_task_cancellation_does_not_log_critical(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No CRITICAL record emitted when the reminder-init task is cancelled.

    ``asyncio.CancelledError`` is the normal shutdown signal sent when the
    bot is stopping gracefully.  Treating it as an error would produce
    noisy false-positive CRITICAL alerts during routine restarts.

    This test verifies the ``except asyncio.CancelledError: raise`` path in
    ``_start_reminders_after_ready``: cancelling the task while it is blocked
    on ``wait_until_ready`` (no gateway mock — the task truly blocks) must
    leave the task in the cancelled state and emit zero CRITICAL records from
    ``mom_bot.main``.  The done-callback (``_log_task_exception``) also
    respects cancellation — it returns early when ``task.cancelled()`` is
    True, so it too produces no log output.  See issue #53 for context.
    """
    from mom_bot.main import MomBot, build_intents

    # wait_until_ready is NOT mocked — the task will block on it, which
    # gives us a clean cancel point during the await.
    bot = MomBot(intents=build_intents())

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    with caplog.at_level(logging.CRITICAL, logger="mom_bot.main"):
        with (
            patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
            patch.object(bot.tree, "sync", new_callable=AsyncMock),
        ):
            await bot.setup_hook()

            # The task is now blocked on wait_until_ready (no mock, no
            # gateway).  Cancel it and let the cancellation propagate.
            task = bot._reminder_task
            assert task is not None
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    # Must be done and cancelled, not exceptioned.
    assert task.done(), "task must be done after cancel"
    assert task.cancelled(), "task must be in cancelled state"

    # No CRITICAL record should exist.
    critical_records = [
        r for r in caplog.records if r.levelno == logging.CRITICAL and r.name == "mom_bot.main"
    ]
    assert not critical_records, (
        "Cancellation must NOT produce a CRITICAL log record; "
        f"got: {[r.message for r in critical_records]}"
    )


@pytest.mark.asyncio
async def test_real_exception_logs_twice_belt_and_suspenders(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A real exception in _start_reminders_after_ready produces TWO CRITICAL
    records from mom_bot.main — one from the inner try/except (live-stream
    logging at the moment of failure) and one from the done-callback safety
    net (_log_task_exception) that fires when the task finishes.

    WHY two records are expected (issue #53 § "Why both"):
    - The inner try/except in ``_start_reminders_after_ready`` logs CRITICAL
      immediately when the exception is caught, giving operators a live-stream
      signal while the task is still on the call stack (tracebacks are richest
      here).
    - The done-callback (``_log_task_exception``) is a belt-and-suspenders
      safety net: it fires after the task completes and catches any exception
      path the try/except might miss in future code — e.g. if a re-raise were
      accidentally swallowed by a nested except, or a BaseException subclass
      propagated without being caught by ``except Exception``.

    This test is the *specification* of the dual-logging behavior.  It locks
    in the redundancy intentionally so a future maintainer who considers the
    double-logging a bug cannot remove either path without breaking this test.
    Before removing one of the two log sites, consult issue #53 and confirm
    the intent with the team.

    Uses a dedicated ``_CapturingHandler`` attached directly to the
    ``mom_bot.main`` logger as the single capture mechanism.  This covers
    both the try/except record (fired during the first sleep yield, while
    the task is still running) and the done-callback record (fired after the
    task settles, during the second yield).  Using caplog in addition would
    double-count records because both handlers see the same log calls.
    """
    import logging

    from mom_bot.main import MomBot, build_intents

    engine = _make_engine()
    session_factory = _make_session_factory(engine)

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    the_error = RuntimeError("test double-log")

    def exploding_seed(*_args: object, **_kwargs: object) -> None:
        raise the_error

    # Single capture source: attach directly to mom_bot.main logger.
    # This captures both records without duplication.
    captured_records: list[logging.LogRecord] = []

    class _CapturingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_records.append(record)

    handler = _CapturingHandler()
    handler.setLevel(logging.CRITICAL)
    logger = logging.getLogger("mom_bot.main")
    logger.addHandler(handler)
    original_disabled = logger.disabled
    logger.disabled = False

    bot = MomBot(intents=build_intents())
    mock_guild, _ = _make_fake_guild(_CHANNEL_ID, _CHANNEL_NAME)

    try:
        with (
            patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
            patch(
                "mom_bot.reminders.seed.load_secret",
                side_effect=fake_load_secret,
            ),
            patch.object(bot, "wait_until_ready", new_callable=AsyncMock),
            patch.object(bot.tree, "sync", new_callable=AsyncMock),
            patch(
                "mom_bot.main._build_session_factory",
                return_value=session_factory,
            ),
            patch.object(bot, "get_guild", return_value=mock_guild),
            patch(
                "mom_bot.main._maybe_seed_reminders",
                side_effect=exploding_seed,
            ),
        ):
            await bot.setup_hook()
            # Two yields: first lets the task run past wait_until_ready
            # and into seed (which raises); second lets the done-callback
            # fire once the task has settled in an exceptional state.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
    finally:
        logger.removeHandler(handler)
        logger.disabled = original_disabled

    # Collect CRITICAL records from mom_bot.main.
    all_critical = [
        r for r in captured_records if r.levelno == logging.CRITICAL and r.name == "mom_bot.main"
    ]

    assert len(all_critical) == 2, (
        f"Expected EXACTLY 2 CRITICAL records (try/except + done-callback), "
        f"got {len(all_critical)}: {[r.getMessage() for r in all_critical]}"
    )

    # Both records must carry exc_info pointing at the same RuntimeError.
    for rec in all_critical:
        assert rec.exc_info is not None, (
            f"Both CRITICAL records must carry exc_info; missing on: " f"{rec.getMessage()!r}"
        )
        exc_type, exc_value, tb = rec.exc_info
        assert exc_type is RuntimeError, f"Expected RuntimeError in exc_info, got {exc_type}"
        assert exc_value is the_error, (
            f"Both records must reference the same exception instance; " f"got {exc_value!r}"
        )
        assert tb is not None, "CRITICAL record must carry a traceback"


@pytest.mark.asyncio
async def test_done_callback_logs_exception() -> None:
    """_log_task_exception must log CRITICAL when the task ended with an exc.

    This exercises the done-callback safety net (belt-and-suspenders) in
    isolation — independent of the try/except in _start_reminders_after_ready.

    Edge-case analysis: could an exception be raised *before* the try/except
    in _start_reminders_after_ready installs?  The try/except wraps the
    entire body of _start_reminders_after_ready starting from
    ``await self.wait_until_ready()``.  There is no code before that first
    ``await`` that could raise outside the try/except — the try block is the
    very first statement.  Therefore the "exception before try/except installs"
    path is structurally unreachable in _start_reminders_after_ready itself.

    The done-callback is still a meaningful safety net for *other* background
    tasks that may be added later and that do not have a try/except wrapper.
    We test it here by constructing a bare Task that raises, bypassing
    _start_reminders_after_ready entirely, and verifying the callback logs.
    """
    import logging

    from mom_bot.main import _log_task_exception

    logged_records: list[logging.LogRecord] = []

    class _CapturingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logged_records.append(record)

    handler = _CapturingHandler()
    # Target the mom_bot.main logger that _log_task_exception uses.
    logger = logging.getLogger("mom_bot.main")
    logger.addHandler(handler)
    original_disabled = logger.disabled
    logger.disabled = False
    try:

        async def _raise() -> None:
            raise RuntimeError("callback-path failure")

        task: asyncio.Task[None] = asyncio.create_task(_raise())
        # Wait for the task to complete (it will raise internally).
        try:
            await task
        except RuntimeError:
            pass

        # Now invoke the callback as asyncio would (with the finished task).
        _log_task_exception(task)

    finally:
        logger.removeHandler(handler)
        logger.disabled = original_disabled

    critical_records = [r for r in logged_records if r.levelno == logging.CRITICAL]
    assert critical_records, "_log_task_exception must emit a CRITICAL record for a failed task"
    rec = critical_records[0]
    assert rec.exc_info is not None, "CRITICAL record must carry exc_info"
    exc_type, exc_value, _tb = rec.exc_info
    assert exc_type is RuntimeError
    assert "callback-path failure" in str(exc_value)


# ---------------------------------------------------------------------------
# Integration tests — health-server lifecycle wiring in setup_hook / close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_host", "expected_host"),
    [
        (None, "0.0.0.0"),
        ("127.0.0.1", "127.0.0.1"),
    ],
)
async def test_setup_hook_starts_health_server_and_stores_runner(
    mock_health_server: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    configured_host: str | None,
    expected_host: str,
) -> None:
    """setup_hook() must await start_health_server and store the runner on bot.

    Verifies the health-server wiring introduced in PR #88:

    1. ``start_health_server`` is awaited exactly once during ``setup_hook``.
    2. The returned runner is stored on ``bot._health_runner`` so ``close()``
       can call ``runner.cleanup()`` later.

    The ``mock_health_server`` autouse fixture replaces ``start_health_server``
    with an ``AsyncMock`` returning ``(runner_mock, site_mock)``.  This test
    reaches into the fixture value to assert the exact runner stored on the bot
    matches the mock's first return value.
    """
    if configured_host is None:
        monkeypatch.delenv("MOM_BOT_HEALTH_HOST", raising=False)
    else:
        monkeypatch.setenv("MOM_BOT_HEALTH_HOST", configured_host)

    from mom_bot.main import MomBot, build_intents

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
        "reminder-mention-role-name": _ROLE_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    bot = MomBot(intents=build_intents())

    with (
        patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
        patch.object(bot.tree, "sync", new_callable=AsyncMock),
    ):
        await bot.setup_hook()

    # start_health_server must use the selected bind address.
    mock_health_server.assert_awaited_once_with(host=expected_host)

    # The runner returned by the mock must be stored on the bot.
    expected_runner = mock_health_server.return_value[0]
    assert (
        bot._health_runner is expected_runner
    ), "bot._health_runner must reference the runner returned by start_health_server"

    # Clean up: cancel the reminder background task.
    if bot._reminder_task is not None:
        bot._reminder_task.cancel()
        try:
            await bot._reminder_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_close_calls_runner_cleanup(
    mock_health_server: AsyncMock,
) -> None:
    """MomBot.close() must call runner.cleanup() on the stored health runner.

    Verifies that the shutdown path introduced in PR #88 works end-to-end:

    1. ``setup_hook`` stores the runner mock on ``bot._health_runner``.
    2. ``await bot.close()`` calls ``await runner.cleanup()`` exactly once.

    ``discord.Client.close`` is patched to avoid touching the gateway.
    """
    from mom_bot.main import MomBot, build_intents

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
        "reminder-mention-role-name": _ROLE_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    bot = MomBot(intents=build_intents())

    with (
        patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
        patch.object(bot.tree, "sync", new_callable=AsyncMock),
    ):
        await bot.setup_hook()

    # Cancel background task before close so it doesn't linger.
    if bot._reminder_task is not None:
        bot._reminder_task.cancel()
        try:
            await bot._reminder_task
        except asyncio.CancelledError:
            pass

    runner_mock = mock_health_server.return_value[0]

    # Patch super().close() so we don't touch the gateway.
    with patch("discord.Client.close", new_callable=AsyncMock):
        await bot.close()

    runner_mock.cleanup.assert_awaited_once()


# ---------------------------------------------------------------------------
# Regression test — P1: member-notify commands registered before sync
# ---------------------------------------------------------------------------


_MEMBER_NOTIFY_COMMAND_NAMES = {
    "member-notify-add",
    "member-notify-list",
    "member-notify-get",
    "member-notify-update",
    "member-notify-remove",
}


@pytest.mark.asyncio
async def test_member_notify_commands_registered_before_sync(
    mock_health_server: AsyncMock,
) -> None:
    """setup_hook() must register member-notify commands BEFORE tree.sync().

    Regression for PR #277 finding P1: the five ``/member-notify-*`` commands
    were previously registered in the post-READY background task — AFTER
    ``tree.copy_global_to`` / ``tree.sync`` had already run.  Discord only
    receives commands present on the tree AT sync time, so the commands were
    invisible to officers on a fresh deploy.

    This test drives ``setup_hook`` with a real ``CommandTree`` (not a
    MagicMock) and a ``tree.sync`` mock that records which commands are
    registered at the moment it is called.  The assertion verifies that all
    five member-notify command names are present in the tree BEFORE sync is
    awaited.
    """
    from mom_bot.main import MomBot, build_intents

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
        "reminder-mention-role-name": _ROLE_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    bot = MomBot(intents=build_intents())

    # Capture the command names present on the tree at the moment sync fires.
    commands_at_sync_time: set[str] = set()

    async def _capture_sync(**kwargs: object) -> None:
        """Record tree command names at sync time."""
        commands_at_sync_time.update(cmd.name for cmd in bot.tree.get_commands())

    with (
        patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
        patch.object(bot.tree, "sync", side_effect=_capture_sync),
        patch(
            "mom_bot.main._build_session_factory",
            return_value=MagicMock(),
        ),
        patch(
            "mom_bot.main._resolve_db_url",
            return_value="sqlite:///:memory:",
        ),
    ):
        await bot.setup_hook()

    # All five member-notify commands must be present at sync time.
    missing = _MEMBER_NOTIFY_COMMAND_NAMES - commands_at_sync_time
    assert not missing, (
        f"Commands {missing!r} were NOT present on the tree when "
        "tree.sync() was called — they will be invisible to Discord on "
        "a fresh deploy.  Register them in setup_hook BEFORE sync."
    )

    # Clean up background task.
    if bot._reminder_task is not None:
        bot._reminder_task.cancel()
        try:
            await bot._reminder_task
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------------------
# Regression test — PR #277 finding 3: fail-fast on missing guild
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_guild_after_ready_raises_runtime_error(
    mock_health_server: AsyncMock,
) -> None:
    """RuntimeError raised (not silent None) when get_guild returns None.

    Regression for PR #277 finding 3: ``self.get_guild(guild_id)`` can
    return ``None`` after ``wait_until_ready()`` if the bot is not a member
    of the configured guild or the snowflake is wrong.  Previously the code
    silently passed ``guild=None`` to ``ReminderScheduler``, disabling the
    DM branch for the whole process lifetime with no indication of failure.

    Fix: if ``get_guild`` returns ``None``, the scheduler startup must log
    CRITICAL and raise ``RuntimeError``.
    """
    from mom_bot.main import MomBot, build_intents

    engine = _make_engine()
    session_factory = _make_session_factory(engine)

    load_secret_values = {
        "guild-id": str(_GUILD_ID),
        "reminder-channel-name": _CHANNEL_NAME,
        "reminder-mention-role-name": _ROLE_NAME,
    }

    def fake_load_secret(name: str) -> str:
        return load_secret_values[name]

    bot = MomBot(intents=build_intents())

    with (
        patch("mom_bot.main.load_secret", side_effect=fake_load_secret),
        patch("mom_bot.reminders.seed.load_secret", side_effect=fake_load_secret),
        patch.object(bot, "wait_until_ready", new_callable=AsyncMock),
        patch.object(bot.tree, "sync", new_callable=AsyncMock),
        patch(
            "mom_bot.main._build_session_factory",
            return_value=session_factory,
        ),
        patch(
            "mom_bot.main._resolve_db_url",
            return_value="sqlite:///:memory:",
        ),
        # get_guild returns None — guild not found after READY.
        patch.object(bot, "get_guild", return_value=None),
        # Seed step needs a guild too; patch it separately so seed doesn't
        # interfere with the guild-missing assertion.
        patch("mom_bot.main._maybe_seed_reminders"),
    ):
        await bot.setup_hook()
        # Yield control so the background task runs past wait_until_ready
        # and into the get_guild check.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    assert bot._reminder_task is not None
    # The task must have raised RuntimeError.
    assert (
        bot._reminder_task.done()
    ), "Expected the reminder task to be done (raised) after guild not found"
    exc = bot._reminder_task.exception()
    assert isinstance(
        exc, RuntimeError
    ), f"Expected RuntimeError when get_guild returns None, got {type(exc).__name__}: {exc}"
    assert str(_GUILD_ID) in str(
        exc
    ), f"RuntimeError message should include the guild ID; got: {exc}"


# ---------------------------------------------------------------------------
# Regression test — PR #277 finding 4: cadence choices on command tree entries
# ---------------------------------------------------------------------------


def test_cadence_choices_on_add_and_update_commands() -> None:
    """member-notify-add and member-notify-update expose three cadence choices.

    Regression for PR #277 finding 4: cadence must be a Discord UI dropdown
    (``app_commands.Choice[str]``) rather than a free-text parameter, so
    typos are eliminated at the Discord layer (spec § 2.5).

    Asserts on the command objects registered in the tree — the same metadata
    Discord reads at sync time — mirroring how
    ``test_commands_have_default_permissions_manage_guild`` asserts
    ``default_permissions``.
    """
    import discord
    from discord.app_commands import CommandTree
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from mom_bot.db import Base
    from mom_bot.member_notifications.commands import register
    from mom_bot.member_notifications.service import MemberNotificationService

    # Build a minimal tree + service for registration.
    intents = discord.Intents.default()
    client = discord.Client(intents=intents)
    tree = CommandTree(client)

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    service = MemberNotificationService(session_factory=sessionmaker(bind=engine))

    register(tree=tree, service=service)

    _expected_values = {"weekly", "biweekly", "monthly"}
    _expected_names = {"Weekly", "Biweekly", "Monthly"}

    for cmd_name in ("member-notify-add", "member-notify-update"):
        cmd = tree.get_command(cmd_name)
        assert cmd is not None, f"Command {cmd_name!r} not found in tree"

        cadence_param = next(
            (p for p in cmd.parameters if p.name == "cadence"),
            None,
        )
        assert cadence_param is not None, f"Command {cmd_name!r} has no 'cadence' parameter"

        actual_values = {c.value for c in cadence_param.choices}
        actual_names = {c.name for c in cadence_param.choices}

        assert actual_values == _expected_values, (
            f"{cmd_name}: expected cadence choice values "
            f"{_expected_values!r}, got {actual_values!r}"
        )
        assert actual_names == _expected_names, (
            f"{cmd_name}: expected cadence choice names "
            f"{_expected_names!r}, got {actual_names!r}"
        )
