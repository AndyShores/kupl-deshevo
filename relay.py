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
import re
import subprocess
import sys
import time
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import web

import config

log = logging.getLogger("relay")

PID_FILE = config.PROJECT_DIR / "relay.pid"
EDGE_PID_FILE = config.PROJECT_DIR / "edge-relay.pid"
OZON_HOME = config.OZON_BASE + "/"
AVITO_HOME = config.AVITO_BASE + "/"
AVITO_JAR_INTERVAL = 600

# Извлекатели DOM для вкладки Авито: страницы — SPA, данные появляются только
# после гидратации, поэтому снимаем их из живого документа, а не из HTML-строки.
AVITO_ITEM_JS = r"""
(() => {
  const txt = el => el ? el.textContent.replace(/\s+/g, ' ').trim() : null;
  if (!document.body) return {ok: false, reason: 'loading'};
  const body = document.body.innerText || '';
  if (/Доступ ограничен|проблема с IP|Подтвердите, что вы не робот|Необычный трафик/i
      .test(body.slice(0, 1200))) return {ok: false, blocked: true};
  const h1 = document.querySelector('[data-marker="item-view/title-info"]');
  if (!h1) {
    if (/Объявление (снято|удалено)|Такого объявления нет|Автор закрыл объявление|объявление не найдено/i
        .test(body)) return {ok: false, removed: true};
    return {ok: false, reason: 'no-title'};
  }
  const sellerRoot = document.querySelector('[data-marker="item-view/seller-info"]');
  const sname = document.querySelector('[data-marker="seller-info/name"]');
  const slink = document.querySelector('[data-marker="seller-link/link"]');
  const rateMeta = document.querySelector('[itemprop="reviewRating"] meta[itemprop="ratingValue"]');
  const rateSpan = document.querySelector('.seller-info-rating span');
  const stext = sellerRoot ? sellerRoot.innerText.replace(/\s+/g, ' ').trim() : '';
  const rev = stext.match(/(\d[\d\s\u00a0]*)\s*отзыв/i);
  const since = stext.match(/На Авито с ([^·|,]+)/i);
  const idEl = document.querySelector('[data-marker="item-view/item-id"]');
  const viewsEl = document.querySelector('[data-marker="item-view/total-views"]');
  const dateEl = document.querySelector('[data-marker="item-view/item-date"]');
  const descEl = document.querySelector('[data-marker="item-view/item-description"]');
  const params = [...document.querySelectorAll('[data-marker="item-view/item-params"] li')]
      .map(txt).filter(Boolean);
  const href = slink ? slink.getAttribute('href') : '';
  return {ok: true, item: {
    id: (idEl && (idEl.innerText.match(/\d{6,}/) || [])[0]) ||
        (location.pathname.match(/_(\d{6,})/) || [])[1] || null,
    title: txt(h1),
    price: txt(document.querySelector('[data-marker="item-view/item-price"]')),
    seller: txt(sname),
    seller_url: href ? new URL(href, location.origin).href : null,
    seller_shop: /\/brands\//.test(href),
    seller_rating: rateMeta ? rateMeta.getAttribute('content') : (rateSpan ? txt(rateSpan) : null),
    seller_reviews: rev ? rev[1].replace(/\s/g, '') : null,
    seller_since: since ? since[1].trim() : null,
    seller_text: stext.slice(0, 600),
    delivery: !!document.querySelector('[data-marker="safedeal-item-card"]') ||
              !!document.querySelector('[data-marker="delivery-item-button-main"]'),
    date: dateEl ? txt(dateEl).replace(/^·\s*/, '') : null,
    views: viewsEl ? txt(viewsEl) : null,
    description: descEl ? txt(descEl) : null,
    params: params,
    city: location.pathname.split('/')[1] || null,
    url: location.href
  }};
})()
"""

AVITO_SEARCH_JS = r"""
(() => {
  const txt = el => el ? el.textContent.replace(/\s+/g, ' ').trim() : null;
  if (!document.body) return {ok: false, reason: 'loading'};
  const body = document.body.innerText || '';
  if (/Доступ ограничен|проблема с IP|Подтвердите, что вы не робот|Необычный трафик/i
      .test(body.slice(0, 1200))) return {ok: false, blocked: true};
  const items = [...document.querySelectorAll('[data-marker="item"]')].map(it => {
    const a = it.querySelector('[data-marker="item-title"]');
    const href = a ? a.getAttribute('href') : null;
    const m = href ? href.match(/_(\d{6,})(?:\?|$)/) : null;
    return {
      id: m ? m[1] : null,
      title: txt(a),
      url: href ? new URL(href, location.origin).href : null,
      price: txt(it.querySelector('[data-marker="item-price"]')),
      location: txt(it.querySelector('[data-marker="item-location"]'))
    };
  }).filter(x => x.title);
  if (!items.length) {
    if (/ничего не найдено|нет объявлений/i.test(body))
      return {ok: true, count: 0, empty: true, items: []};
    return {ok: false, reason: 'no-items'};
  }
  return {ok: true, count: items.length, empty: false, items: items.slice(0, 60)};
})()
"""

_proc = None
_cdp = None
_client = None
_tabs: dict[str, dict] = {}
_ready_lock = asyncio.Lock()
_tab_lock = asyncio.Lock()
_SUPERVISOR_TASK = None


# ---------------- Edge / CDP ----------------

def _kill_edge_tree() -> None:
    """Закрыть Edge релея по профилю (launcher-pid может умереть раньше браузера)."""
    ps = ("Get-CimInstance Win32_Process -Filter \"name='msedge.exe'\" | "
          "Where-Object {$_.CommandLine -like '*edge-relay-profile*'} | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
          "-ErrorAction SilentlyContinue }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=30)
    except Exception as e:
        log.warning("kill edge (profile) failed: %s", e)
    try:
        pid = int(EDGE_PID_FILE.read_text(encoding="ascii").strip())
        subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=15)
    except (OSError, ValueError):
        pass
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
            try:
                await _cdp.send("Browser.getVersion", timeout=5)
                return
            except Exception as e:
                log.warning("CDP не отвечает (%s) — перезапускаю Edge",
                            type(e).__name__)
                await _drop_cdp()
                _kill_edge_tree()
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
    async with _tab_lock:
        return await _fetch_site_locked(site, path)


async def _fetch_site_locked(site: str, path: str) -> dict:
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


# ---------------- Авито: навигация вкладки + извлечение DOM ----------------

_avito_nav_lock = asyncio.Lock()


async def _eval_js(tab: dict, expr: str, timeout: float = 25.0):
    r = await _cdp.send(
        "Runtime.evaluate",
        {"expression": expr, "returnByValue": True, "awaitPromise": True},
        session_id=tab["session_id"], timeout=timeout,
    )
    res = r.get("result", {})
    if res.get("exceptionDetails"):
        raise RuntimeError("JS: " + str(res["exceptionDetails"])[:200])
    return res.get("result", {}).get("value")


async def _navigate_extract(tab: dict, url: str, expr: str,
                            timeout: float = 50.0) -> dict:
    """Перейти на url и опрашивать извлекатель, пока страница не догрузится."""
    await _cdp.send("Page.navigate", {"url": url},
                    session_id=tab["session_id"], timeout=30)
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            val = await _eval_js(tab, expr)
        except Exception:
            val = None  # контекст уничтожен навигацией — нормально
        if isinstance(val, dict):
            last = val
            if val.get("ok") or val.get("blocked") or val.get("removed"):
                return val
        await asyncio.sleep(1)
    return last or {"ok": False, "error": "timeout"}


async def avito_page(kind: str, path: str, timeout: float = 50.0) -> dict:
    """kind=item|search — навигация вкладки Авито и снятие данных из DOM."""
    expr = AVITO_ITEM_JS if kind == "item" else AVITO_SEARCH_JS
    async with _avito_nav_lock:
        for attempt in (1, 2):
            await _ensure_ready()
            tab = _tabs.get("avito")
            if not tab:
                await _ensure_ready(force=True)
                tab = _tabs.get("avito")
            try:
                res = await _navigate_extract(tab, config.AVITO_BASE + path,
                                              expr, timeout)
            except Exception as e:
                log.warning("avito %s %s…: %s — перезапуск Edge",
                            kind, path[:60], e)
                await _ensure_ready(force=True)
                continue
            if res.get("ok") or res.get("removed"):
                return res
            if res.get("blocked"):
                log.info("avito blocked (%s) — re-navigate", kind)
                await _renavigate("avito")
                await asyncio.sleep(6)
                continue
            log.info("avito %s: %s", kind, res)
        return {"ok": False, "error": "не удалось прочитать страницу Авито"}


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
    ok = False
    try:
        if _cdp is not None:
            await _cdp.send("Browser.getVersion", timeout=3)
            ok = True
    except Exception:
        ok = False
    return web.json_response({"ok": ok, "tabs": sorted(_tabs)})


async def dom_site(site: str, url: str, js: str, wait_ms: int) -> dict:
    """Навигация вкладки на url + выполнение JS в отрисованном DOM."""
    async with _tab_lock:
        for attempt in (1, 2):
            await _ensure_ready()
            tab = _tabs.get(site)
            if not tab:
                await _ensure_ready(force=True)
                tab = _tabs.get(site)
                if not tab:
                    return {"ok": False, "error": "no tab"}
            try:
                await _cdp.send("Page.navigate", {"url": url},
                                session_id=tab["session_id"], timeout=45)
            except Exception as e:
                log.warning("nav %s: %s — рестарт Edge", site, e)
                await _ensure_ready(force=True)
                continue
            await asyncio.sleep(max(1.0, wait_ms / 1000.0))
            try:
                r = await _cdp.send(
                    "Runtime.evaluate",
                    {"expression": js, "awaitPromise": True,
                     "returnByValue": True},
                    session_id=tab["session_id"], timeout=30)
            except Exception as e:
                log.warning("dom eval %s: %s — рестарт Edge", site, e)
                await _ensure_ready(force=True)
                continue
            val = r.get("result", {}).get("value")
            if val is not None:
                return {"ok": True, "value": val}
            await asyncio.sleep(3)
        return {"ok": False, "error": "dom failed"}


async def handle_dom(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad json"}, status=400)
    url = str(body.get("url") or "")
    js = str(body.get("js") or "")
    try:
        wait_ms = int(body.get("wait_ms") or 8000)
    except (TypeError, ValueError):
        wait_ms = 8000
    allowed = (url.startswith("https://www.avito.ru/")
               or url.startswith("https://www.ozon.ru/"))
    if not allowed or not js:
        return web.json_response({"ok": False, "error": "bad args"}, status=400)
    site = "avito" if "avito.ru" in url else "ozon"
    res = await dom_site(site, url, js, wait_ms)
    return web.json_response(res)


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
    global _SUPERVISOR_TASK
    PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    app = web.Application()
    app.router.add_get("/healthz", handle_health)
    app.router.add_get("/fetch", handle_fetch)
    app.router.add_post("/dom", handle_dom)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", config.RELAY_PORT)
    await site.start()
    log.info("HTTP-релей на 127.0.0.1:%s", config.RELAY_PORT)
    # держим ссылку: задачи без ссылок GC убивает (баг 11.12: супервизор исчезал)
    _SUPERVISOR_TASK = asyncio.create_task(_supervisor())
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