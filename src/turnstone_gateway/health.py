"""The /health endpoint and the state it reports.

Read-only, no secrets, no commands. Published on the home network so the future Monitoring
System can read it. Standard library only: a tiny HTTP responder on asyncio streams.

`GET /health` always answers 200 while the gateway process is alive; the body says how it is:
  status "ok"        every reported check is ok
  status "degraded"  at least one check failed
  status "starting"  no check has reported yet
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from . import __version__

log = logging.getLogger(__name__)


class HealthState:
    """Latest result of every watchdog check. Checks call `report`; the endpoint calls `snapshot`."""

    def __init__(self) -> None:
        self._started = time.time()
        self._checks: dict[str, dict[str, Any]] = {}

    def report(self, name: str, ok: bool, detail: str = "") -> None:
        previous = self._checks.get(name)
        now = time.time()
        since = previous["since"] if previous and previous["ok"] == ok else now
        self._checks[name] = {"ok": ok, "detail": detail, "since": since, "checked": now}

    def snapshot(self) -> dict[str, Any]:
        if not self._checks:
            status = "starting"
        elif all(c["ok"] for c in self._checks.values()):
            status = "ok"
        else:
            status = "degraded"
        return {
            "status": status,
            "service": "turnstone-gateway",
            "version": __version__,
            "uptime_seconds": round(time.time() - self._started, 1),
            "checks": {
                name: {
                    "ok": c["ok"],
                    "detail": c["detail"],
                    "since": round(c["since"], 1),
                    "checked": round(c["checked"], 1),
                }
                for name, c in sorted(self._checks.items())
            },
        }


def _response(code: int, reason: str, body: dict[str, Any]) -> bytes:
    payload = json.dumps(body).encode("utf-8")
    head = (
        f"HTTP/1.1 {code} {reason}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    )
    return head.encode("ascii") + payload


class HealthServer:
    def __init__(self, state: HealthState, host: str, port: int) -> None:
        self.state, self.host, self.port = state, host, port
        self._server: Optional[asyncio.AbstractServer] = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        # port 0 in tests: learn the real port
        self.port = self._server.sockets[0].getsockname()[1]
        log.info("health endpoint listening", extra={"host": self.host, "port": self.port})

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
            except (asyncio.TimeoutError, ValueError):
                return
            parts = line.decode("latin-1").split()
            if len(parts) < 2:
                writer.write(_response(400, "Bad Request", {"error": "bad request"}))
            elif parts[0] != "GET":
                writer.write(_response(405, "Method Not Allowed", {"error": "read-only endpoint"}))
            elif parts[1].split("?", 1)[0] == "/health":
                writer.write(_response(200, "OK", self.state.snapshot()))
            else:
                writer.write(_response(404, "Not Found", {"error": "not found"}))
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
