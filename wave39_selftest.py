# -*- coding: utf-8 -*-
"""Wave 39 (26.12.2026): метрики релея в панели по HTTP (GET /stats).

Проблема: веб-панель (webadmin) крутится внутри процесса бота и делала
`import relay` → relay_stats() всегда возвращала ЛОКАЛЬНЫЕ нули процесса
бота, хотя релей — отдельный процесс (aiohttp на 127.0.0.1:RELAY_PORT).
Фикс: в relay.py добавлен GET /stats (handle_stats), в webadmin.py
_relay_health() ходит по HTTP на config.RELAY_URL + "/stats".

Герметичный прогон: Edge/реальный релей не поднимаются, сеть только
localhost на ephemeral-портах.
"""
import asyncio
import io
import json
import os
import socket
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

import config  # noqa: E402
import relay  # noqa: E402
import webadmin  # noqa: E402

CHECKS = 0
FAILS = []


def check(name, ok, detail=""):
    global CHECKS
    CHECKS += 1
    if ok:
        print("OK   " + name)
    else:
        FAILS.append(name)
        print("FAIL " + name + (" :: " + str(detail) if detail else ""))


async def _start_app(app: web.Application):
    """AppRunner на 127.0.0.1:0 (ephemeral port); вернуть (runner, port)."""
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port


# ---------------- 1. GET /stats в собранном приложении релея ----------------

async def test_relay_stats_route():
    print("== 1. relay._build_app(): GET /stats отдаёт relay_stats() ==")
    app = relay._build_app()
    routes = {r.resource.canonical for r in app.router.routes()
              if r.resource is not None}
    check("маршруты /healthz /fetch /dom /stats зарегистрированы",
          {"/healthz", "/fetch", "/dom", "/stats"} <= routes,
          sorted(routes))
    runner, port = await _start_app(app)
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.get(f"http://127.0.0.1:{port}/stats") as resp:
                check("GET /stats → 200", resp.status == 200, resp.status)
                body = await resp.json()
        expected = relay.relay_stats()
        check("ответ содержит _meta", "_meta" in body)
        check("ответ содержит per-site статистику",
              any(k != "_meta" for k in body) is True, sorted(body))
        check("ответ == relay_stats() (JSON round-trip)", body == expected,
              f"body={body} expected={expected}")
    finally:
        await runner.cleanup()


# ---------------- 2. _relay_health() по HTTP: живой stub-сервер -------------

async def test_health_live_stub():
    print("== 2. webadmin._relay_health() получает /stats по HTTP ==")
    stub_payload = {"ozon": {"attempts": 1}, "_meta": {}}

    async def handle_stats(request):
        return web.json_response(stub_payload)

    stub = web.Application()
    stub.router.add_get("/stats", handle_stats)
    runner, port = await _start_app(stub)
    old_url = config.RELAY_URL
    try:
        config.RELAY_URL = f"http://127.0.0.1:{port}"
        # блокирующий urllib — в треде, иначе он сам блокирует loop
        # stub-сервера и получает таймаут вместо ответа
        health = await asyncio.to_thread(webadmin._relay_health)
        check("_relay_health() возвращает dict со stub-статистикой",
              health == stub_payload, health)
        check("in-process import relay больше не используется "
              "(stub-сервер ≠ состояние процесса бота)",
              health is not None and health != relay.relay_stats())
    finally:
        await runner.cleanup()
        config.RELAY_URL = old_url


# ---------------- 3. мёртвый порт → None без исключения -------------------

async def test_health_dead_port():
    print("== 3. _relay_health() на мёртвом порту → None (без исключения) ==")
    dead = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dead.bind(("127.0.0.1", 0))  # bind без listen: connect → refused
    dead_port = dead.getsockname()[1]
    old_url = config.RELAY_URL
    try:
        config.RELAY_URL = f"http://127.0.0.1:{dead_port}"
        health = webadmin._relay_health()
        check("мёртвый порт → None (панель деградирует как раньше)",
              health is None, health)
    finally:
        config.RELAY_URL = old_url
        dead.close()


# ---------------- 4. кривой ответ → None -----------------------------------

async def test_health_bad_shape():
    print("== 4. /stats с ответом неверной формы → None ==")

    async def handle_bad(request):
        return web.json_response(["not", "a", "dict"])

    bad = web.Application()
    bad.router.add_get("/stats", handle_bad)
    runner, port = await _start_app(bad)
    old_url = config.RELAY_URL
    try:
        config.RELAY_URL = f"http://127.0.0.1:{port}"
        health = await asyncio.to_thread(webadmin._relay_health)
        check("список вместо dict → None", health is None, health)
    finally:
        await runner.cleanup()
        config.RELAY_URL = old_url


async def main():
    await test_relay_stats_route()
    await test_health_live_stub()
    await test_health_dead_port()
    await test_health_bad_shape()
    check("config.RELAY_URL восстановлен после тестов",
          config.RELAY_URL == f"http://127.0.0.1:{config.RELAY_PORT}",
          config.RELAY_URL)
    print("wave39: %d/%d OK" % (CHECKS - len(FAILS), CHECKS))
    if FAILS:
        for f in FAILS:
            print("  FAIL: " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))