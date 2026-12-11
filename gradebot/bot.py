import asyncio
import contextlib

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

from .db import Database
from .mcp_auth import McpConfig, McpOAuth
from .monitor import Monitor
from .network import network_sessions
from .telegram.layout import parse_spec as parse_spec
from .telegram.middleware import AccessMiddleware as AccessMiddleware
from .telegram.routes import create_router as create_router
from .telegram.states import Dialog as Dialog
from .telegram.ui import confirmation as confirmation
from .telegram.ui import given_name as given_name
from .telegram.ui import help_message as help_message
from .telegram.ui import menu as menu
from .telegram.ui import registration_summary as registration_summary


async def run_bot(
    db: Database,
    token: str,
    interval: int,
    contact_username: str = "",
    proxy_url: str | None = None,
    *,
    mcp_config: McpConfig | None = None,
) -> None:
    """Run polling, cache refresh, delivery and optional MCP on the same database owner."""
    if db.admin_id() is None:
        raise ValueError("Назначьте админа: gradebot admin TELEGRAM_ID")
    async with network_sessions(proxy_url) as (telegram, session), Bot(token=token, session=telegram) as bot:
        monitor = Monitor(db, session, bot, interval)
        dispatcher = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
        mcp_oauth = None
        web = contextlib.nullcontext()
        if mcp_config is not None:
            from .mcp_http import serve_mcp

            identity = await bot.me()
            mcp_oauth = McpOAuth(db, mcp_config, identity.username or "")
            web = serve_mcp(mcp_oauth, interval)
        dispatcher.include_router(create_router(db, monitor, contact_username, mcp_oauth=mcp_oauth))
        async with web as http_task:
            refresh = asyncio.create_task(monitor.run(interval))
            delivery = asyncio.create_task(monitor.run_delivery())
            try:
                if http_task is None:
                    await dispatcher.start_polling(bot)
                else:
                    polling = asyncio.create_task(dispatcher.start_polling(bot))
                    done, _ = await asyncio.wait((polling, http_task), return_when=asyncio.FIRST_COMPLETED)
                    if http_task in done:
                        if not polling.done():
                            await dispatcher.stop_polling()
                            await polling
                        await http_task
                        raise RuntimeError("The MCP HTTP server stopped unexpectedly")
                    await polling
            finally:
                for task in (refresh, delivery):
                    task.cancel()
                for task in (refresh, delivery):
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
