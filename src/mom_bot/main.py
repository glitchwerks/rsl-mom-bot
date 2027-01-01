"""mom-bot entry point — boot discord.py client and register /ping.

Reads ``MOM_BOT_ENV`` (``dev`` or ``prod``) and resolves the bot token and
guild ID from Azure Key Vault via :mod:`mom_bot.config`.  Registers a single
guild-scoped ``/ping`` slash command that returns the bot version and uptime.

The :func:`make_client` factory is intentionally separated from
:func:`main` so tests can instantiate the client without invoking
:meth:`discord.Client.run` (which would attempt a live gateway connection).

Scheduler wiring (plan § 6)
----------------------------
:meth:`MomBot.setup_hook` syncs slash commands and then spawns a task that
awaits :meth:`discord.Client.wait_until_ready` before seeding reminders and
starting the scheduler loop.  Awaiting ``wait_until_ready`` directly from
``setup_hook`` would deadlock the bot (#41): discord.py calls ``setup_hook``
before ``connect()``, and the READY event (which unblocks
``wait_until_ready``) only fires after ``connect()`` runs.  The task is
stored on ``bot._reminder_task`` to prevent garbage collection.

Session factory
---------------
:func:`_build_session_factory` delegates to
:func:`mom_bot.db.build_session_factory`, which constructs a SQLAlchemy
:class:`sessionmaker` from the ``MOM_BOT_DATABASE_URL`` environment variable.
In dev, the variable may be omitted and the code falls back to a local SQLite
file ``./mom-bot.db``.  In production, ``MOM_BOT_DATABASE_URL`` **must** be
set to a Postgres URL; AAD-token injection is applied automatically.
Migrations are applied by CI before deploy (Phase 3, #91) — not at bot
startup.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import cast

import discord
import uvicorn
from aiohttp import web
from discord import app_commands
from sqlalchemy.orm import Session, sessionmaker

from mom_bot import __version__
from mom_bot.config import load_secret
from mom_bot.db import build_session_factory as _build_session_factory
from mom_bot.health import start_health_server
from mom_bot.maintenance import MaintenanceCommandTree, guarded_gateway
from mom_bot.maintenance import gate as maintenance_gate
from mom_bot.member_activity.scheduler import AutoKickScheduler
from mom_bot.member_activity.service import MemberActivityService
from mom_bot.member_notifications.commands import register as _register_member_notifications
from mom_bot.member_notifications.service import MemberNotificationService
from mom_bot.new_member_alerts.commands import register as _register_new_member_alerts
from mom_bot.new_member_alerts.service import NewMemberAlertService
from mom_bot.post_conditions.client import SiegeWebClient
from mom_bot.post_conditions.commands import register as _register_post_conditions
from mom_bot.reminders.mention_audit import audit_reminder_mentions
from mom_bot.reminders.scheduler import ReminderScheduler
from mom_bot.reminders.seed import _maybe_seed_reminders
from mom_bot.roles import run_preflight
from mom_bot.roles.seed import seed_day_role_map
from mom_bot.sidecar import build_app
from mom_bot.telemetry import configure_azure_monitor

_logger = logging.getLogger(__name__)

# Recorded once at module import; used to compute uptime in /ping responses.
_started_at: float = time.monotonic()


def _log_task_exception(task: asyncio.Task[object]) -> None:
    """Done-callback safety net: log CRITICAL if a background task raised.

    Attached via :meth:`asyncio.Task.add_done_callback` to the reminder-init
    task.  Handles the cases where an exception escapes the try/except in
    :meth:`MomBot._start_reminders_after_ready` (belt-and-suspenders) and
    where other future background tasks lack a try/except wrapper.

    Args:
        task: The completed :class:`asyncio.Task` being inspected.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        _logger.critical(
            "Background task %r died with exception",
            task.get_name(),
            exc_info=exc,
        )


# ---------------------------------------------------------------------------
# Session factory (patchable in tests via mock of _build_session_factory)
# ---------------------------------------------------------------------------

_DEFAULT_DB_URL = "sqlite:///./mom-bot.db"


def _resolve_db_url() -> str:
    """Return the configured database URL.

    Reads ``MOM_BOT_DATABASE_URL`` from the environment; falls back to a
    local SQLite file ``./mom-bot.db`` when the variable is absent (developer
    convenience).

    Returns:
        The database URL string to pass to ``build_session_factory``.
    """
    return os.environ.get("MOM_BOT_DATABASE_URL", _DEFAULT_DB_URL)


class MomBot(discord.Client):
    """mom-bot Discord client.

    Subclasses :class:`discord.Client` to own the slash-command tree and
    perform guild-scoped command sync inside :meth:`setup_hook`.

    Attributes:
        tree: The slash-command tree bound to this client instance.
        guild: The target guild as a :class:`discord.Object`; populated by
            :meth:`setup_hook` after ``guild-id`` is resolved from Key Vault.
        _db_session_factory: Shared SQLAlchemy session factory built once
            during :meth:`setup_hook` and reused by command services and
            gateway event handlers.
        _reminder_task: The asyncio task running the reminder scheduler;
            stored to prevent garbage collection.
        _auto_kick_task: The asyncio task running the inactive-member sweep;
            created after gateway READY and stored to prevent garbage
            collection.
        _health_runner: The aiohttp AppRunner for the /healthz server;
            stored so :meth:`close` can shut it down cleanly.
        _siege_client: The :class:`~mom_bot.post_conditions.client.\
SiegeWebClient` instance registered via :func:`make_client`; stored so
            :meth:`close` can close its aiohttp session on shutdown.
        _sidecar_task: The asyncio task running the in-process uvicorn
            sidecar server; stored to prevent garbage collection and to
            allow :meth:`close` to drain it on shutdown.  Set to ``None``
            until :meth:`on_ready` fires and the guild object is valid.
        _sidecar_server: The :class:`uvicorn.Server` instance serving the
            FastAPI sidecar; stored so :meth:`close` can signal it to stop
            by setting ``should_exit = True`` before awaiting the task.
        _preflight_done: Once-guard flag; set to ``True`` after the first
            :func:`~mom_bot.roles.run_preflight` call so that Discord's
            possible re-emission of ``on_ready`` on reconnect does not
            re-run the preflight check (plan #76 AC #3).
    """

    def __init__(self, intents: discord.Intents) -> None:
        """Initialise the client with the provided intents.

        Args:
            intents: The :class:`discord.Intents` flag set to request from the
                gateway.  Use :func:`build_intents` to build the locked spec.
        """
        super().__init__(intents=intents)
        self.tree: app_commands.CommandTree = MaintenanceCommandTree(self)
        self.guild: discord.Object | None = None
        self._db_session_factory: sessionmaker[Session] | None = None
        self._reminder_task: asyncio.Task[None] | None = None
        self._auto_kick_task: asyncio.Task[None] | None = None
        self._health_runner: web.AppRunner | None = None
        self._siege_client: SiegeWebClient | None = None
        self._sidecar_task: asyncio.Task[None] | None = None
        self._sidecar_server: uvicorn.Server | None = None
        self._deferred_startup_tasks: set[asyncio.Task[None]] = set()
        self._join_lock = asyncio.Lock()
        self._maintenance_reconcile_task: asyncio.Task[None] | None = None
        # Once-guard: preflight runs once per process lifetime even if Discord
        # re-emits on_ready on reconnect (plan #76 AC #3).
        self._preflight_done: bool = False

    async def setup_hook(self) -> None:
        """Sync slash commands and spawn the post-READY init task.

        Called by discord.py before the gateway connects (between login and
        ``connect``).  Must return promptly so the gateway can connect and
        the READY event can fire — awaiting
        :meth:`~discord.Client.wait_until_ready` directly here would
        deadlock the bot (see #41).

        The reminder-init logic that requires a connected gateway is spawned
        as :meth:`_start_reminders_after_ready`, which awaits READY itself.

        Raises:
            mom_bot.config.ConfigError: If ``guild-id`` is absent from Key
                Vault.
            ValueError: If the stored guild-id cannot be cast to ``int``.
            discord.HTTPException: If the slash-command sync request fails.
        """
        # Start the /healthz HTTP server before gateway connect so the ACA
        # liveness probe can reach it as soon as the container is up.
        health_host = os.environ.get("MOM_BOT_HEALTH_HOST", "0.0.0.0")
        runner, _site = await start_health_server(host=health_host)
        self._health_runner = runner
        _logger.info("Health server started on %s:8080", health_host)

        guild_id = int(load_secret("guild-id"))
        self.guild = discord.Object(id=guild_id)

        # Register member-notify commands BEFORE sync so Discord receives
        # the full command set on every deploy (fix for PR #277 finding P1).
        # The session factory only needs the DB URL — no gateway connection
        # required — so it is safe to build here in setup_hook.
        self._db_session_factory = _build_session_factory(_resolve_db_url())
        mn_service = MemberNotificationService(session_factory=self._db_session_factory)
        _register_member_notifications(tree=self.tree, service=mn_service)

        new_member_alert_service = NewMemberAlertService(session_factory=self._db_session_factory)
        _register_new_member_alerts(
            tree=self.tree,
            service=new_member_alert_service,
        )

        self.tree.copy_global_to(guild=self.guild)
        with maintenance_gate.admitted() as allowed:
            if allowed:
                await self.tree.sync(guild=self.guild)
                _logger.info("Synced slash commands to guild %s", guild_id)
            else:

                async def sync_after_resume() -> None:
                    await self.tree.sync(guild=self.guild)
                    _logger.info("Synced slash commands to guild %s after resume", guild_id)

                self._defer_startup("command-sync", sync_after_resume)

        # Reminder init must happen AFTER gateway READY but cannot be
        # awaited here (would deadlock — see #41).  Spawn as a task and
        # return so discord.py can proceed to connect().
        self._reminder_task = asyncio.create_task(
            self._start_reminders_after_ready(),
            name="reminder-init",
        )
        # Belt-and-suspenders: BOTH this done-callback AND the try/except
        # inside _start_reminders_after_ready will fire on a real exception,
        # producing TWO CRITICAL log records for the same failure.  This is
        # intentional — operator-observability redundancy (#53).  The inner
        # try/except logs at the moment of failure (rich live-stream signal);
        # this callback is a safety net for exception paths the try/except
        # might miss in future code (e.g. if a nested except swallows the
        # re-raise, or a BaseException subclass bypasses ``except Exception``).
        # A maintainer who thinks the double-logging is a bug should consult
        # issue #53 and run test_real_exception_logs_twice_belt_and_suspenders
        # to confirm the behavior is intentionally locked.
        self._reminder_task.add_done_callback(_log_task_exception)

    async def _start_reminders_after_ready(self) -> None:
        """Wait for gateway READY, then seed and run the scheduler loop.

        Spawned as a background task by :meth:`setup_hook`.  Lives for the
        bot's lifetime — the trailing ``await scheduler.run()`` is the main
        scheduler loop, not just an init step.

        The seed step reads ``guild-id`` and ``reminder-channel-name`` from
        Key Vault and resolves the channel name to a snowflake by calling
        ``bot.get_guild(int(guild_id)).text_channels`` (#47, #49).  Guild
        selection is deterministic — the ``guild-id`` KV secret picks the
        right guild even when the bot account is a member of multiple guilds
        simultaneously.  Resolution happens once on first boot; the snowflake
        is stored in the DB.

        Any unexpected exception is logged at CRITICAL with full traceback
        and re-raised so the task ends in an exceptional state — important
        for shutdown-hook awaiters and for the done-callback safety net
        added in #53.

        Raises:
            asyncio.CancelledError: Propagated without logging (normal
                shutdown signal, not an error).
            mom_bot.config.ConfigError: If a required KV secret is absent,
                the bot has no guilds, or the named channel is not found.
                Logged at CRITICAL before re-raising.
            Exception: Any other unexpected exception is logged at CRITICAL
                before re-raising.
        """
        try:
            await self.wait_until_ready()

            factory = _build_session_factory(_resolve_db_url())

            # Seed the reminder table on first boot from Key Vault (plan § 4).
            # Pass self so seed.py can resolve the channel name → snowflake.
            with maintenance_gate.admitted() as allowed:
                if allowed:
                    with factory() as session:
                        _maybe_seed_reminders(session, self)
                else:

                    async def seed_after_resume() -> None:
                        with factory() as session:
                            _maybe_seed_reminders(session, self)

                    self._defer_startup("reminder-seed", seed_after_resume)

            # Run the scheduler loop for the bot's lifetime (plan § 6).
            guild_id = int(load_secret("guild-id"))
            live_guild = self.get_guild(guild_id)
            if live_guild is None:
                _logger.critical(
                    "Guild %d not found after bot READY — " "cannot start scheduler",
                    guild_id,
                )
                raise RuntimeError(f"Guild {guild_id} not found after bot READY")
            # Observe current reminder-ping capability without editing guild
            # permissions, schedules, or historical delivery records.
            try:
                with factory() as session:
                    mention_audit = audit_reminder_mentions(session, live_guild)
                level = (
                    logging.WARNING
                    if mention_audit["blocked"] or mention_audit["unknown"]
                    else logging.INFO
                )
                _logger.log(
                    level,
                    "Reminder role mention preflight: configured=%d ready=%d blocked=%d unknown=%d",
                    mention_audit["configured"],
                    mention_audit["ready"],
                    mention_audit["blocked"],
                    mention_audit["unknown"],
                )
            except Exception:
                # Diagnostics must not prevent either scheduler from starting.
                # Cancellation inherits BaseException and still propagates.
                _logger.warning("Reminder role mention preflight unavailable; scheduler continues")
            scheduler = ReminderScheduler(self, factory, guild=live_guild)
            auto_kick_scheduler = AutoKickScheduler(self, live_guild, factory)
            self._auto_kick_task = asyncio.create_task(
                auto_kick_scheduler.run(),
                name="auto-kick-scheduler",
            )
            self._auto_kick_task.add_done_callback(_log_task_exception)
            _logger.info("Reminder scheduler started")
            _logger.info("Auto-kick scheduler started")
            try:
                await scheduler.run()
            finally:
                if self._auto_kick_task is not None and not self._auto_kick_task.done():
                    self._auto_kick_task.cancel()
                    try:
                        await self._auto_kick_task
                    except asyncio.CancelledError:
                        pass
        except asyncio.CancelledError:
            raise  # shutdown signal — not an error, do not log
        except Exception:
            # Also re-raised so add_done_callback's _log_task_exception sees
            # the exception.  Two CRITICAL records will appear in logs — see
            # issue #53 and test_real_exception_logs_twice_belt_and_suspenders
            # for rationale.
            _logger.critical(
                "Reminder init task failed; scheduler did not start",
                exc_info=True,
            )
            raise

    async def on_ready(self) -> None:
        """Log connection, seed day-role map, run preflight, start sidecar.

        Emits a structured INFO record with the bot user, guild count, member
        count, and raw intent bitfield value so operators can verify the
        gateway session at a glance.

        Also seeds (or refreshes) the ``day_role_map`` table via
        :func:`~mom_bot.roles.seed.seed_day_role_map`.  The seed is wrapped in
        a broad ``try/except`` so a transient failure (e.g. KV unavailable,
        Discord API blip) does not bring down the bot — Discord can call
        ``on_ready`` multiple times across reconnects, and missing one seed
        cycle is preferable to crashing.

        Runs :func:`~mom_bot.roles.run_preflight` once per process lifetime
        (guarded by ``self._preflight_done``).  Emits the
        ``role_preflight_complete`` INFO log line (plan #76 AC #3).  Failure
        is caught and logged so a misconfigured hierarchy does not prevent the
        bot from starting.

        Finally, starts the in-process FastAPI sidecar via
        :func:`~mom_bot.sidecar.build_app` and uvicorn on port ``8001``.
        The sidecar is started here (not in :meth:`setup_hook`) because
        :func:`~mom_bot.sidecar.build_app` requires a fully connected
        :class:`discord.Guild` object — only available after READY.  The
        uvicorn server runs as an asyncio task on the same event loop as
        the Discord gateway.

        Sidecar startup is idempotent: if this method is called again after
        a reconnect and the sidecar task is already running, it is left
        untouched.
        """
        member_count = sum(g.member_count or 0 for g in self.guilds)
        _logger.info(
            "Connected as %s (id=%s); guilds=%d members=%d intents=%s",
            self.user,
            self.user.id if self.user else None,
            len(self.guilds),
            member_count,
            self.intents.value,
        )

        # Seed day-role map — best-effort; failure is logged, not raised.
        try:
            with maintenance_gate.admitted() as allowed:
                if allowed:
                    factory = _build_session_factory(_resolve_db_url())
                    await seed_day_role_map(self, factory)
                else:

                    async def role_seed_after_resume() -> None:
                        factory = _build_session_factory(_resolve_db_url())
                        await seed_day_role_map(self, factory)

                    self._defer_startup("day-role-seed", role_seed_after_resume)
        except Exception:
            _logger.exception(
                "day_role_map seed failed; bot continues without updated "
                "role map — will retry on next on_ready"
            )

        # Run role-hierarchy preflight once per process lifetime (plan #76 AC
        # #3).  The once-guard prevents duplicate runs on Discord reconnects
        # that re-emit on_ready.  Failure is logged but does not crash the bot
        # — the existing log line inside run_preflight is the AC log artifact;
        # no duplication needed here.
        if not self._preflight_done:
            guild_id = int(load_secret("guild-id"))
            live_guild = self.get_guild(guild_id)
            if live_guild is not None:
                try:
                    run_preflight(
                        guild=live_guild,
                        session_factory=_build_session_factory(_resolve_db_url()),
                    )
                    self._preflight_done = True
                except Exception:
                    _logger.exception(
                        "run_preflight failed; bot continues — "
                        "role hierarchy may be misconfigured"
                    )
            else:
                _logger.warning(
                    "run_preflight skipped: get_guild(%s) returned None",
                    guild_id,
                )

        # Start the FastAPI sidecar on port 8001.  Idempotent: if the task
        # is already running (reconnect scenario), leave it untouched.
        if self._sidecar_task is None or self._sidecar_task.done():
            self._start_sidecar()
        if maintenance_gate.enabled and (
            self._maintenance_reconcile_task is None or self._maintenance_reconcile_task.done()
        ):
            self._maintenance_reconcile_task = asyncio.create_task(
                self._reconcile_joins_after_resume(), name="maintenance-join-reconcile"
            )
            self._maintenance_reconcile_task.add_done_callback(_log_task_exception)

    @guarded_gateway
    async def on_member_join(self, member: discord.Member) -> None:
        """Welcome a newly joined human member in the configured channel.

        Args:
            member: The guild member whose join event Discord dispatched.
        """
        await self._handle_member_join(member)

    def _record_join_for_delivery(self, member: discord.Member) -> bool:
        """Persist the join claim before Discord I/O, under the short join lock."""
        factory = self._db_session_factory
        if not maintenance_gate.enabled:
            try:
                if factory is None:
                    raise RuntimeError("Database session factory is not initialized")
                MemberActivityService(factory).record_join(
                    member.guild.id,
                    member.id,
                    datetime.datetime.now(datetime.UTC).replace(tzinfo=None),
                )
            except Exception:
                _logger.exception(
                    "Failed to record join activity for member %d in guild %d",
                    member.id,
                    member.guild.id,
                )
            return True

        if factory is None:
            _logger.error("Cannot claim join without database session factory")
            return False
        joined_at = member.joined_at
        if (
            not isinstance(joined_at, datetime.datetime)
            or joined_at.tzinfo is None
            or joined_at.utcoffset() is None
        ):
            _logger.warning("Cannot claim join without Discord timestamp for member %d", member.id)
            return False
        try:
            return MemberActivityService(factory).claim_join(
                member.guild.id,
                member.id,
                joined_at.astimezone(datetime.UTC).replace(tzinfo=None),
            )
        except Exception:
            _logger.exception(
                "Failed to claim join activity for member %d in guild %d",
                member.id,
                member.guild.id,
            )
            return False

    async def _handle_member_join(self, member: discord.Member) -> None:
        """Claim one join before any welcome or officer notification."""
        if member.bot:
            return

        if self.guild is None or member.guild.id != self.guild.id:
            return

        async with self._join_lock:
            if not self._record_join_for_delivery(member):
                return

        await self._send_welcome_message(member)

        try:
            alert_factory = self._db_session_factory
            if alert_factory is None:
                raise RuntimeError("Database session factory is not initialized")
            alert_service = NewMemberAlertService(session_factory=alert_factory)
            subscriber_ids = alert_service.list_subscriber_ids(str(self.guild.id))
        except Exception:
            _logger.exception(
                "Failed to load new-member alert subscribers for guild %d",
                self.guild.id,
            )
            return

        for user_id in subscriber_ids:
            officer = member.guild.get_member(int(user_id))
            if officer is None:
                continue
            if officer.guild_permissions.manage_guild is not True:
                continue
            try:
                await officer.send(f"New member joined the guild: {member.mention}")
            except (discord.Forbidden, discord.HTTPException):
                logging.getLogger("mom_bot.new_member_alerts.delivery").warning(
                    "Failed to send new-member alert for member %d to officer %s",
                    member.id,
                    user_id,
                    exc_info=True,
                )

    async def _reconcile_joins_after_resume(self) -> None:
        """Replay current guild joins from a durable pause window once per resume."""
        completed: tuple[datetime.datetime, datetime.datetime] | None = None
        while True:
            await asyncio.sleep(30)
            window = maintenance_gate.reconciliation_window()
            if window is None or window == completed or self.guild is None:
                continue
            guild = self.get_guild(self.guild.id)
            if guild is None or not self.is_ready():
                continue
            try:
                if await self._reconcile_joins_once(guild, window):
                    completed = window
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Maintenance join reconciliation failed; retrying")

    async def _reconcile_joins_once(
        self, guild: discord.Guild, window: tuple[datetime.datetime, datetime.datetime]
    ) -> bool:
        """Scan current members, replay eligible joins, and retry on interruption."""
        examined = 0
        eligible = 0
        for_start, through = window
        async for member in guild.fetch_members(limit=None):
            examined += 1
            joined_at = member.joined_at
            if (
                member.bot
                or not isinstance(joined_at, datetime.datetime)
                or joined_at.tzinfo is None
                or joined_at.utcoffset() is None
            ):
                continue
            joined = joined_at.astimezone(datetime.UTC)
            if for_start <= joined <= through:
                eligible += 1
                await self.on_member_join(member)
                factory = self._db_session_factory
                if factory is None:
                    raise RuntimeError("Join reconciliation has no database session factory")
                if not MemberActivityService(factory).has_join_claim(
                    guild.id, member.id, joined.replace(tzinfo=None)
                ):
                    raise RuntimeError("Join reconciliation did not record an eligible join")
        if maintenance_gate.reconciliation_window() != window:
            return False
        _logger.info(
            "Maintenance join reconciliation complete: examined=%d eligible=%d",
            examined,
            eligible,
        )
        return True

    async def _send_welcome_message(self, member: discord.Member) -> None:
        """Send the configured welcome message to a newly joined member.

        Args:
            member: The guild member whose join event Discord dispatched.
        """
        channel_secret = "new-members-channel-id"
        try:
            channel_id = int(load_secret(channel_secret))
        except Exception:
            _logger.exception(
                "Failed to resolve channel ID from secret %r for member %d; "
                "welcome message not sent",
                channel_secret,
                member.id,
            )
            return

        raw_channel = self.get_channel(channel_id)
        if raw_channel is None:
            try:
                raw_channel = await self.fetch_channel(channel_id)
            except (discord.Forbidden, discord.HTTPException):
                _logger.error(
                    "New-members channel %d not found; welcome message not sent",
                    channel_id,
                    exc_info=True,
                )
                return

        if not isinstance(raw_channel, discord.abc.Messageable) and not callable(
            getattr(raw_channel, "send", None)
        ):
            _logger.warning(
                "New-members channel %d is not messageable for member %d; "
                "welcome message not sent",
                channel_id,
                member.id,
            )
            return

        channel = cast(discord.abc.Messageable, raw_channel)
        try:
            await channel.send(
                f"👋 Welcome, {member.mention}! Glad to have you here.\n"
                "Please post a screenshot of your in-game player profile.\n"
                "Someone from the team will swing by shortly to help you settle in — hang tight!"
            )
        except (discord.Forbidden, discord.HTTPException):
            _logger.warning(
                "Failed to send welcome message for member %d to channel %d",
                member.id,
                channel_id,
                exc_info=True,
            )
            return

        _logger.info(
            "Sent welcome message for member %d to channel %d",
            member.id,
            channel_id,
        )

    @guarded_gateway
    async def on_message(self, message: discord.Message) -> None:
        """Record the first guild message from a tracked human member.

        Args:
            message: Discord message dispatched by the gateway.
        """
        if message.author.bot:
            return

        if message.guild is None:
            return

        if self.guild is None or message.guild.id != self.guild.id:
            return

        factory = self._db_session_factory
        if factory is None:
            raise RuntimeError("Database session factory is not initialized")
        activity_service = MemberActivityService(factory)
        message_at = message.created_at.astimezone(datetime.UTC).replace(tzinfo=None)
        activity_service.record_first_message(
            message.guild.id,
            message.author.id,
            message_at,
        )

    def _defer_startup(self, name: str, operation: Callable[[], Awaitable[None]]) -> None:
        """Retry a startup action skipped by the portable pause after resume."""

        async def retry() -> None:
            while True:
                await asyncio.sleep(5)
                with maintenance_gate.admitted() as allowed:
                    if not allowed:
                        continue
                    try:
                        await operation()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _logger.exception("Deferred %s failed; retrying", name)
                        continue
                    return

        task = asyncio.create_task(retry(), name=f"maintenance-{name}")
        self._deferred_startup_tasks.add(task)
        task.add_done_callback(self._deferred_startup_tasks.discard)
        task.add_done_callback(_log_task_exception)

    def _start_sidecar(self) -> None:
        """Build the FastAPI sidecar and start it under uvicorn on port 8001.

        Called from :meth:`on_ready` once the guild object is valid.  The
        uvicorn server runs as an asyncio task on the same event loop as the
        Discord gateway so both halves share a single event loop.

        The task is stored on ``self._sidecar_task`` to prevent garbage
        collection and to allow :meth:`close` to drain it on shutdown.  The
        server instance is stored on ``self._sidecar_server`` so
        :meth:`close` can set ``should_exit = True`` to initiate a graceful
        shutdown.

        Secret loading
        --------------
        ``api_key`` is fetched from ``load_secret("discord-bot-api-key")``,
        which applies the ``{env}-`` prefix automatically (same pattern as all
        other operational secrets; no new Container Apps env var required).

        Guild object
        ------------
        ``client.get_guild(int(guild_id))`` returns the live
        :class:`discord.Guild` (which has member lists, roles, etc.) rather
        than the ``discord.Object`` stored on ``self.guild`` (which is only
        a snowflake wrapper used for slash-command sync).
        """
        api_key = load_secret("discord-bot-api-key")
        guild_id = int(load_secret("guild-id"))
        guild = self.get_guild(guild_id)
        if guild is None:
            _logger.error(
                "Sidecar startup skipped: get_guild(%s) returned None; "
                "bot may not be a member of guild %s",
                guild_id,
                guild_id,
            )
            return

        session_factory = _build_session_factory(_resolve_db_url())
        app = build_app(
            api_key=api_key,
            bot=self,
            guild=guild,
            session_factory=session_factory,
        )

        config = uvicorn.Config(app, host="0.0.0.0", port=8001, log_level="info")
        server = uvicorn.Server(config)
        self._sidecar_server = server

        self._sidecar_task = asyncio.create_task(
            server.serve(),
            name="sidecar-server",
        )
        self._sidecar_task.add_done_callback(_log_task_exception)
        _logger.info("Sidecar server starting on 0.0.0.0:8001")

    async def close(self) -> None:
        """Shut down ancillary resources then close the gateway connection.

        Overrides :meth:`discord.Client.close` to ensure the aiohttp health
        server runner, the in-process uvicorn sidecar, and the siege-web HTTP
        client session are cleaned up before the process exits.  All cleanup
        is best-effort: failures are logged but not re-raised so the gateway
        close still proceeds.

        Sidecar shutdown sequence
        -------------------------
        1. Set ``self._sidecar_server.should_exit = True`` — signals uvicorn
           to stop accepting new connections and begin draining.
        2. Await ``self._sidecar_task`` — waits until uvicorn has drained
           in-flight requests and fully stopped.

        Container Apps sends SIGTERM with a configurable grace period (default
        30 s) before forcibly terminating the container; the sequence above
        ensures the sidecar has a chance to flush in-flight requests before
        the process exits.
        """
        for task in tuple(self._deferred_startup_tasks):
            task.cancel()
        if self._deferred_startup_tasks:
            await asyncio.gather(*self._deferred_startup_tasks, return_exceptions=True)
        if self._maintenance_reconcile_task is not None:
            self._maintenance_reconcile_task.cancel()
            await asyncio.gather(self._maintenance_reconcile_task, return_exceptions=True)

        # Drain the sidecar server before closing the gateway.
        if self._sidecar_server is not None:
            self._sidecar_server.should_exit = True
        if self._sidecar_task is not None and not self._sidecar_task.done():
            try:
                await self._sidecar_task
                _logger.info("Sidecar server drained and stopped")
            except Exception:
                _logger.warning(
                    "Sidecar server shutdown encountered an error",
                    exc_info=True,
                )

        if self._health_runner is not None:
            try:
                await self._health_runner.cleanup()
                _logger.info("Health server shut down cleanly")
            except Exception:
                _logger.warning(
                    "Health server shutdown encountered an error",
                    exc_info=True,
                )
        if self._siege_client is not None:
            try:
                await self._siege_client.close()
                _logger.info("SiegeWebClient session closed cleanly")
            except Exception:
                _logger.warning(
                    "SiegeWebClient session close encountered an error",
                    exc_info=True,
                )
        await super().close()


def build_intents() -> discord.Intents:
    """Build the locked-spec intents flag set.

    Enables exactly the four intents required by the bot:
    ``GUILDS``, ``GUILD_MEMBERS``, ``GUILD_SCHEDULED_EVENTS``, and
    ``GUILD_MESSAGES``. All
    other privileged intents (``MESSAGE_CONTENT``, ``GUILD_PRESENCES``)
    are intentionally left off.

    Returns:
        A :class:`discord.Intents` instance with the locked flags set.
    """
    intents = discord.Intents.none()
    intents.guilds = True
    intents.members = True
    intents.guild_scheduled_events = True
    intents.guild_messages = True
    return intents


def configure_logging() -> None:
    """Configure root logging to stdout with a structured format.

    Sets the root logger level to INFO and applies a plain-text format
    that is grep-friendly and JSON-ingestible once App Insights export
    is wired in Epic 1.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def make_client(
    siege_client: SiegeWebClient | None = None,
) -> MomBot:
    """Construct the configured client without running it.

    Registers the ``/ping`` command and the three post-condition commands on
    the client's command tree.  The client is not connected and
    :meth:`~MomBot.setup_hook` is not called until
    :meth:`discord.Client.run` (or :meth:`~discord.Client.start`) is
    invoked.

    Args:
        siege_client: A pre-constructed :class:`~mom_bot.post_conditions.\
client.SiegeWebClient` to use for the post-condition commands.  When
            ``None`` (the default for production) the client is built
            here by calling ``load_secret`` to resolve the siege-web URL
            and bot token from Azure Key Vault.  Pass an explicit instance
            in tests to avoid Key Vault round-trips.

    Returns:
        A fully-configured :class:`MomBot` instance ready to be started.
    """
    client = MomBot(intents=build_intents())

    @client.tree.command(
        name="ping",
        description="Health check — replies with pong + bot version + uptime",
    )
    async def ping(interaction: discord.Interaction) -> None:  # noqa: RUF006
        """Respond to /ping with the bot version and process uptime.

        Args:
            interaction: The slash-command interaction from Discord.
        """
        uptime_seconds = int(time.monotonic() - _started_at)
        await interaction.response.send_message(
            f"pong! version={__version__} uptime={uptime_seconds}s",
            ephemeral=True,
        )

    # Register post-condition slash commands.  The SiegeWebClient is
    # constructed once at boot so the token is resolved from Key Vault once
    # and reused across all command invocations.
    if siege_client is None:
        siege_client = SiegeWebClient(
            base_url=load_secret("siege-web-url"),
            token=load_secret("siege-web-bot-token"),
        )
    _logger.info("Configured siege-web base URL: %s", siege_client.base_url)
    # Store on the bot so MomBot.close() can close the aiohttp session.
    client._siege_client = siege_client
    _register_post_conditions(tree=client.tree, siege_client=siege_client)

    return client


def main() -> None:
    """Entry point — boot the client and run until disconnect.

    Loads the Discord bot token from Key Vault, constructs the client via
    :func:`make_client`, and blocks until the gateway connection closes.
    """
    configure_logging()
    # Configure Azure Monitor telemetry early (before any request handling).
    # If APPLICATIONINSIGHTS_CONNECTION_STRING is absent the call is a no-op.
    configure_azure_monitor()
    token = load_secret("discord-token")
    client = make_client()
    client.run(token)


if __name__ == "__main__":
    main()
