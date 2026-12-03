import asyncio
import json
import logging

from turnstone_gateway.health import HealthServer, HealthState
from turnstone_gateway.logsetup import JsonFormatter


async def _request(port: int, raw: bytes) -> tuple[int, dict]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw)
    await writer.drain()
    data = await reader.read()
    writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body)


def _with_server(coro_factory):
    async def scenario():
        state = HealthState()
        server = HealthServer(state, "127.0.0.1", 0)
        await server.start()
        try:
            return await coro_factory(state, server.port)
        finally:
            await server.stop()

    return asyncio.run(scenario())


def test_health_starting_then_ok_then_degraded():
    async def body(state, port):
        get = b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n"
        code, first = await _request(port, get)
        state.report("turnstone_console", True, "200")
        _, second = await _request(port, get)
        state.report("model_backend", False, "node-2 backend down")
        _, third = await _request(port, get)
        return code, first, second, third

    code, first, second, third = _with_server(body)
    assert code == 200
    assert first["status"] == "starting" and first["service"] == "turnstone-gateway"
    assert second["status"] == "ok" and second["checks"]["turnstone_console"]["ok"] is True
    assert third["status"] == "degraded"
    assert third["checks"]["model_backend"]["detail"] == "node-2 backend down"


def test_health_is_read_only_and_only_one_path():
    async def body(state, port):
        post = await _request(port, b"POST /health HTTP/1.1\r\nHost: x\r\n\r\n")
        other = await _request(port, b"GET /config HTTP/1.1\r\nHost: x\r\n\r\n")
        query = await _request(port, b"GET /health?x=1 HTTP/1.1\r\nHost: x\r\n\r\n")
        junk = await _request(port, b"\r\n")
        return post[0], other[0], query[0], junk[0]

    assert _with_server(body) == (405, 404, 200, 400)


def test_since_only_changes_when_the_result_changes():
    state = HealthState()
    state.report("c", True)
    first = state.snapshot()["checks"]["c"]["since"]
    state.report("c", True)
    assert state.snapshot()["checks"]["c"]["since"] == first
    state._checks["c"]["since"] -= 100
    state.report("c", False, "boom")
    assert state.snapshot()["checks"]["c"]["since"] > first - 50


def test_json_log_line_carries_extra_fields():
    record = logging.LogRecord("gw", logging.INFO, "f", 1, "hello %s", ("there",), None)
    record.port = 8787
    line = json.loads(JsonFormatter().format(record))
    assert line["msg"] == "hello there" and line["level"] == "INFO" and line["port"] == 8787
