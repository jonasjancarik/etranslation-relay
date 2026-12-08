"""A small relay that turns eTranslation's callback API into one you can poll."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import socket
import sys

import httpx
import uvicorn

from .apps import Relay, create_api, create_callbacks
from .config import ConfigError, Settings
from .etranslation import Client
from .store import Store
from .worker import Worker

log = logging.getLogger("etranslation_relay")


_CALLBACK_TOKEN = re.compile(r"(/callback/[^/]+/)[^/]+")


class RedactCallbackTokens(logging.Filter):
    """Keeps callback signatures out of the access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _CALLBACK_TOKEN.sub(r"\1<redacted>", a) if isinstance(a, str) else a
                for a in record.args)
        return True


class PortRouter:
    """Serves one ASGI app per listening port from a single server."""

    def __init__(self, apps: dict[int, object]):
        self.apps = apps

    async def __call__(self, scope, receive, send):
        port = (scope.get("server") or (None, None))[1]
        app = self.apps.get(port)
        if app is None:
            if scope["type"] == "http":
                await send({"type": "http.response.start", "status": 404, "headers": []})
                await send({"type": "http.response.body", "body": b""})
            return
        await app(scope, receive, send)


def _listen(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


async def serve(settings: Settings) -> None:
    store = Store(settings.db_path)
    async with httpx.AsyncClient(headers={"User-Agent": "etranslation-relay"}) as http:
        client = Client(settings, http)
        worker = Worker(settings, store, client)
        relay = Relay(settings, store, client, worker)
        router = PortRouter({settings.api_port: create_api(relay),
                             settings.callback_port: create_callbacks(relay)})
        sockets = [_listen(settings.api_host, settings.api_port),
                   _listen(settings.callback_host, settings.callback_port)]
        server = uvicorn.Server(uvicorn.Config(router, lifespan="off", proxy_headers=False,
                                               server_header=False, log_level="info"))
        logging.getLogger("uvicorn.access").addFilter(RedactCallbackTokens())
        log.info("API on %s:%s, callbacks on %s:%s, eTranslation calls back at %s/callback/...",
                 settings.api_host, settings.api_port, settings.callback_host,
                 settings.callback_port, settings.public_url)
        worker_task = asyncio.create_task(worker.run())
        try:
            await server.serve(sockets=sockets)
        finally:
            worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker_task
            store.close()


def main() -> None:
    os.umask(0o077)  # the database is readable by this user only
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        sys.exit(f"etranslation-relay: {exc}. See .env.example.")
    asyncio.run(serve(settings))
