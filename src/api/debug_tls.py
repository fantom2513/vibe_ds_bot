"""Optional, mutually authenticated listener, independent of the admin API."""
import asyncio
import logging
import socket
import ssl
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path

from uvicorn import Config, Server

logger = logging.getLogger(__name__)
CERTS = Path("/run/vibe-debug")


class _DebugServer(Server):
    def capture_signals(self):
        # The primary API server already owns process signals.
        return nullcontext()


@asynccontextmanager
async def debug_listener(app, certs: Path, *, host="0.0.0.0", port=37461):
    config = Config(
        app, host=host, port=port, log_config=None, access_log=False,
        proxy_headers=False, ws="none", lifespan="off", limit_concurrency=8,
        timeout_graceful_shutdown=5, ssl_cert_reqs=ssl.CERT_REQUIRED,
        ssl_certfile=str(certs / "server.crt"), ssl_keyfile=str(certs / "server.key"),
        ssl_ca_certs=str(certs / "client.crt"),
    )
    try:
        config.load()
        # Pre-bind so that an occupied debug port cannot make Uvicorn exit the bot.
        sock = socket.create_server((host, port))
    except OSError:
        logger.exception("Debug API disabled: check mTLS files and port")
        yield None
        return

    with sock:
        server = _DebugServer(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started and not task.done():
                await asyncio.sleep(0.01)
            if task.done():
                await task
                raise RuntimeError("Debug API failed to start")
            yield sock.getsockname()[1]
        finally:
            server.should_exit = True
            await task


@asynccontextmanager
async def music_debug_api(bot):
    if not CERTS.is_dir():
        yield
        return

    from src.api.debug import create_debug_app
    from src.bot.music.debug import MusicDebug

    debug = MusicDebug(bot)
    try:
        async with debug_listener(create_debug_app(bot, debug), CERTS):
            yield
    finally:
        await debug.close()
