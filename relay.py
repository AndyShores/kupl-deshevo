# -*- coding: utf-8 -*-
"""CDP-релей Ozon/Avito: живой Edge за экраном + локальный HTTP-фасад.

Зачем: Ozon (Variti) и Авито (proof-of-work) режут «сырые» HTTP-клиенты —
им нужен контекст настоящего браузера, прошедшего JS-челлендж. Релей держит
вкладки ozon.ru и avito.ru и выполняет same-origin fetch из них, возвращая
боту JSON/HTML как обычный API.

Для бота: GET http://127.0.0.1:9077/fetch?site=ozon&path=/api/...
Ответ: {"ok": true, "status": 200, "body": "..."} либо {"ok": false, "error": ...}.

Дополнительно каждые 10 минут выгружает куки avito.ru в avito-cookies.json —
avito_api.py ходит обычным curl_cffi (проверено: одного jar достаточно).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time

import aiohttp
from aiohttp import web

import config

log = logging.getLogger("relay")

PID_FILE = config.PROJECT_DIR / "relay.pid"
EDGE_PID_FILE = config.PROJECT_DIR / "edge-relay.pid"
OZON_HOME = config.OZON_BASE + "/"
AVITO_HOME = config.AVITO_BASE + "/"
AVITO_JAR_INTERVAL = 600

_proc = None
_cdp = None
_client = None
_tabs: dict[str, dict] = {}
_ready_lock = asyncio.Lock()


# ---------------- Edge / CDP ----------------

def _kill_edge_tree() -> None:
    try:
        pid = int(EDGE_PID_FILE.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return
    try:
        subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=15)
    except Exception as e:
        log.warning("taskkill edge failed: %s", e)
    EDGE_PID_FILE.unlink(missing_ok=True)


def start_edge() -> None:
    global _proc
    if _proc is not None and _proc.poll() is None:
        return
    config.ensure_dirs()
    _kill_edge_tree()
    cmd = [
        config.EDGE_EXE,
        f"--remote-debugging-port={config.RELAY_CDP_PORT}",
        f"--user-data-dir={config.EDGE_RELAY_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-position=-32000,-32000",
        OZON_HOME,
    ]
    _proc = subprocess.Popen(cmd)
    EDGE_PID_FILE.write_text(str(_proc.pid), encoding="ascii")
    log.info("Edge (relay) запущен, PID %s", _proc.pid)


class Cdp:
    def __init__(self, ws):
        self.ws = ws
        self._id = 0
        self._lock = asyncio.Lock()

    async def send(self, method: str, params: dict | None = None,
                   session_id: str | None = None, timeout: float = 45.0):
        async with self._lock:  # один ws — строго последовательные запросы
            self._id += 1
            mid = self._id
            msg = {"id": mid, "method": method, "params": params or {}}
            if session_id:
                msg["sessionId"] = session_id
            await self.ws.send_str(json.dumps(msg))
            while True:
                raw = await asyncio.wait_for(self.ws.receive(), timeout)
                if raw.type in ("closed", "eof"):
                    raise ConnectionError("CDP websocket закрыт")
                data = json.loads(raw.data)
                if data.get("id") == mid:
                    if "error" in data:
                        raise RuntimeError(f"CDP {method}: {data['error']}")
                    return data.get("result", {})


async def _open_cdp():
    client = aiohttp.ClientSession()
    version_url = f"http://127.0.0.1:{config.RELAY_CDP_PORT}/json/version"
    ws_url = None
    deadline = time.time() + 40
    while time.time() < deadline:
        try:
            async with client.get(version_url,
                                  timeout=aiohttp.ClientTimeout(total=3)) as r:
                if r.status == 200:
                    ws_url = (await r.json()).get("webSocketDebuggerUrl")
                    break
        except Exception:
            pass
        await asyncio.sleep(1)
    if not ws_url:
        await client.close()
        raise ConnectionError("CDP /json/version не отвечает за 40 с")
    ws = await client.ws_connect(ws_url, heartbeat=30,
                                 max_msg_size=64 * 1024 * 1024)
    return client, Cdp(ws)


async def _ensure_tab(site: str, home: str) -> bool:
    """Найти/создать вкладку сайта. Возвращает True, если создали новую."""
    targets = (await _cdp.send("Target.getTargets"))["targetInfos"]
    pages = [t for t in targets if t.get("type") == "page"]
    tid = None
    for t in pages:
        u = t.get("url", "")
        if site == "ozon" and "ozon.ru" in u:
            tid = t["targetId"]
            break
        if site == "avito" and "avito.ru" in u:
            tid = t["targetId"]
            break
    fresh = False
    if not tid:
        tid = (await _cdp.send("Target.createTarget", {"url": home}))["targetId"]
        fresh = True
    res = await _cdp.send("Target.attachToTarget",
                          {"targetId": tid, "flatten": True})
    _tabs[site] = {"target_id": tid, "session_id": res["sessionId"]}
    return fresh


async def _drop_cdp() -> None:
    global _cdp, _client
    try:
        if _client:
            await _client.close()
    except Exception:
        pass
    _cdp = None
    _client = None


async def _ensure_ready(force: bool = False) -> None:
    global _cdp
    async with _ready_lock:
        if force:
            await _drop_cdp()
            _kill_edge_tree()
        if _cdp is not None:
            return
        config.ensure_dirs()
        start_edge()
        _client, _cdp = await _open_cdp()
        fresh_oz = await _ensure_tab("ozon", OZON_HOME)
        fresh_av = await _ensure_tab("avito", AVITO_HOME)
        if fresh_oz or fresh_av:
            await asyncio.sleep(12)  # челленджам время
        log.info("relay готов, вкладки: %s", sorted(_tabs))


# ---------------- fetch ----------------

def _is_blocked(site: str, res: dict) -> bool:
    s = int(res.get("status") or 0)
    body = str(res.get("body") or "")
    if s == 0:
        return True
    if site == "ozon":
        if s != 200:
            return True
        head = body[:300000]
        if '"incidentId"' in head:
            return True
        return '"widgetStates"' not in head and '"layout"' not in head
    return s != 200 or "Доступ ограничен" in body[:5000]


async def _evaluate_fetch(tab: dict, site: str, path: str) -> dict:
    headers = {"accept": "application/json"} if site == "ozon" else {}
    if site == "ozon":
        headers["x-o3-app-name"] = "dweb_client"
    expr = (
        "(async()=>{try{const r=await fetch(%s,{credentials:'include',headers:%s});"
        "const t=await r.text();return JSON.stringify({status:r.status,body:t})}"
        "catch(e){return JSON.stringify({status:0,body:'JSERR '+String(e)})}})()"
    ) % (json.dumps(path), json.dumps(headers))
    r = await _cdp.send(
        "Runtime.evaluate",
        {"expression": expr, "awaitPromise": True, "returnByValue": True},
        session_id=tab["session_id"], timeout=config.OZON_FETCH_TIMEOUT,
    )
    val = r.get("result", {}).get("value")
    if not val:
        raise RuntimeError("пустой результат evaluate")
    return json.loads(val)


async def _renavigate(site: str) -> None:
    tab = _tabs.get(site)
    home = OZON_HOME if site == "ozon" else AVITO_HOME
    if not tab:
        return
    try:
        await _cdp.send("Page.navigate", {"url": home},
                        session_id=tab["session_id"])
    except Exception as e:
        log.warning("renavigate %s: %s", site, e)
        _tabs.pop(site, None)


async def fetch_site(site: str, path: str) -> dict:
    for attempt in (1, 2):
        await _ensure_ready()
        tab = _tabs.get(site)
        if not tab:
            await _ensure_ready(force=True)
            tab = _tabs.get(site)
        try:
            res = await _evaluate_fetch(tab, site, path)
        except Exception as e:
            log.warning("fetch %s %s…: %s — перезапуск Edge", site, path[:50], e)
            await _ensure_ready(force=True)
            continue
        if not _is_blocked(site, res):
            return {"ok": True, "status": int(res.get("status") or 0),
                    "body": str(res.get("body") or "")}
        log.info("blocked %s status=%s (попытка %d) — re-navigate",
                 site, res.get("status"), attempt)
        await _renavigate(site)
        await asyncio.sleep(10 if site == "ozon" else 6)
    return {"ok": False, "error": "blocked"}


# ---------------- куки Авито для curl_cffi ----------------

async def refresh_avito_jar() -> None:
    await _ensure_ready()
    cookies = (await _cdp.send("Storage.getCookies"))["cookies"]
    jar = {c["name"]: c["value"] for c in cookies
           if "avito.ru" in c.get("domain", "")}
    if not jar:
        return
    ver = await _cdp.send("Browser.getVersion")
    payload = {"ts": time.time(), "ua": ver.get("userAgent"), "cookies": jar}
    tmp = config.AVITO_COOKIES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, config.AVITO_COOKIES_FILE)
    log.info("куки Авито сохранены (%d шт.)", len(jar))


# ---------------- HTTP-фасад ----------------

async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": _cdp is not None, "tabs": sorted(_tabs)})


async def handle_fetch(request: web.Request) -> web.Response:
    site = request.query.get("site", "")
    path = request.query.get("path", "")
    if site not in ("ozon", "avito") or not path.startswith("/"):
        return web.json_response({"ok": False, "error": "bad args"}, status=400)
    try:
        res = await fetch_site(site, path)
    except Exception as e:
        log.error("fetch %s: %s", site, e)
        return web.json_response({"ok": False, "error": str(e)[:200]}, status=502)
    return web.json_response(res)


async def _supervisor() -> None:
    last_jar = 0.0
    while True:
        try:
            await _ensure_ready()
            if time.time() - last_jar > AVITO_JAR_INTERVAL:
                await refresh_avito_jar()
                last_jar = time.time()
        except Exception as e:
            log.error("supervisor: %s", e)
            await _drop_cdp()
        await asyncio.sleep(60)


async def main() -> None:
    PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    app = web.Application()
    app.router.add_get("/healthz", handle_health)
    app.router.add_get("/fetch", handle_fetch)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", config.RELAY_PORT)
    await site.start()
    log.info("HTTP-релей на 127.0.0.1:%s", config.RELAY_PORT)
    asyncio.create_task(_supervisor())
    await asyncio.Event().wait()


def _stop(*_):
    log.info("остановка релея")
    _kill_edge_tree()
    sys.exit(0)


if __name__ == "__main__":
    for h in list(logging.root.handlers):
        logging.root.removeHandler(h)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(config.PROJECT_DIR / "relay.log",
                                      encoding="utf-8"),
                  logging.StreamHandler()],
    )
    import signal
    signal.signal(signal.SIGTERM, _stop)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        _stop()