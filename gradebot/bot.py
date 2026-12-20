import asyncio
import contextlib

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage

from .db import Database
from .groups import Groups
from .mcp_auth import McpConfig, McpOAuth
from .monitor import GroupMonitors, Monitor
from .network import network_sessions
from .telegram.layout import parse_spec as parse_spec
from .telegram.middleware import AccessMiddleware as AccessMiddleware
from .telegram.routes import create_router as create_router
from .telegram.states import Dialog as Dialog
from .telegram.storage import DraftIsolation
from .telegram.ui import confirmation as confirmation
from .telegram.ui import given_name as given_name
from .telegram.ui import help_message as help_message
from .telegram.ui import menu as menu
from .telegram.ui import registration_summary as registration_summary
from .transition import Transition


async def run_bot(
    db: Database,
    token: str,
    interval: int,
    contact_username: str = "",
    proxy_url: str | None = None,
    *,
    new_token: str | None = None,
    mcp_config: McpConfig | None = None,
) -> None:
    """Run polling, cache refresh, delivery and optional MCP on the same database owner."""
    if not db.global_ids() and db.admin_id() is None:
        raise ValueError("Назначьте админа: gradebot admin TELEGRAM_ID")
    async with (
        network_sessions(proxy_url) as (telegram, session),
        Bot(token=token, session=telegram) as bot,
        contextlib.AsyncExitStack() as stack,
    ):
        groups = stack.enter_context(contextlib.closing(Groups(db)))
        transition = None
        if new_token:
            destination = Bot(token=new_token, session=telegram)
            if destination.id == bot.id:
                raise ValueError("Two distinct Telegram bots are required")
            identity = await destination.me()
            if not identity.username:
                raise ValueError("Missing destination username")
            transition = Transition(groups, bot, destination, identity.username)
            telegram.middleware(transition.route)
            bot = destination
        monitor = Monitor(db, session, bot, interval)
        monitors = GroupMonitors(monitor)
        mcp_oauth = None
        web = contextlib.nullcontext()
        if mcp_config is not None:
            from .mcp_http import serve_mcp

            identity = await bot.me()
            mcp_oauth = McpOAuth(db, mcp_config, identity.username or "", groups)
            web = serve_mcp(mcp_oauth, interval)

        def make_dispatcher() -> Dispatcher:
            """Keep dialog state and polling lifetimes independent for each bot."""
            storage = MemoryStorage()
            dispatcher = Dispatcher(storage=storage, events_isolation=DraftIsolation(storage))
            if transition:
                dispatcher.message.outer_middleware(transition.guard)
                dispatcher.callback_query.outer_middleware(transition.guard)
            dispatcher.include_router(
                create_router(
                    db, monitor, contact_username, mcp_oauth=mcp_oauth, groups=groups, monitors=monitors,
                    migration_enabled=transition is not None,
                )
            )
            return dispatcher

        dispatcher = make_dispatcher()

        async def poll() -> None:
            """Let only the destination own signals and keep the shared session open."""
            async with asyncio.TaskGroup() as tasks:
                legacy = None
                if transition and transition.active():
                    legacy = make_dispatcher()
                    tasks.create_task(transition.run(legacy))
                try:
                    await dispatcher.start_polling(bot, close_bot_session=False)
                finally:
                    if legacy and transition.active():
                        with contextlib.suppress(RuntimeError):
                            await legacy.stop_polling()

        async with web as http_task:
            async with asyncio.TaskGroup() as workers:
                refresh = workers.create_task(supervise_refresh(monitors, groups))
                try:
                    if http_task is None:
                        await poll()
                    else:
                        polling = workers.create_task(poll())
                        done, _ = await asyncio.wait((polling, http_task), return_when=asyncio.FIRST_COMPLETED)
                        if http_task in done:
                            if not polling.done():
                                await dispatcher.stop_polling()
                                await polling
                            await http_task
                            raise RuntimeError("The MCP HTTP server stopped unexpectedly")
                        await polling
                finally:
                    refresh.cancel()


async def supervise_refresh(monitors: GroupMonitors, groups: Groups) -> None:
    """Stop polling on unexpected worker termination so the service manager can restart both."""
    await monitors.run(groups.stores)
    raise RuntimeError("The refresh worker stopped unexpectedly")
