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
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import web

import config

log = logging.getLogger("relay")

PID_FILE = config.PROJECT_DIR / "relay.pid"
EDGE_PID_FILE = config.PROJECT_DIR / "edge-relay.pid"
OZON_HOME = config.OZON_BASE + "/"
AVITO_HOME = config.AVITO_BASE + "/"
YANDEX_HOME = config.YANDEX_BASE + "/"
AVITO_JAR_INTERVAL = 600

_proc = None
_cdp = None
_client = None
_tabs: dict[str, dict] = {}
_ready_lock = asyncio.Lock()
_tab_lock = asyncio.Lock()  # глобальный лок — фолбэк при RELAY_PER_SITE_LOCKS=False
_SUPERVISOR_TASK = None

# ---------------- wave 35: per-site locks + global tab cap + метрики ----------------
# Один Edge: ws сериализуется локком Cdp, поэтому разные сайты можно гонять
# параллельно; один и тот же сайт — строго последовательно (риск блока).
# Клубы читаются через getattr(config, ...) с дефолтами в модуле:
#   RELAY_PER_SITE_LOCKS   (default True)  — per-site локи вместо глобального
#   RELAY_MAX_TABS         (default 3)     — глобальный кап на одновременные вкладки
#   RELAY_SITE_TIMEOUT_<SITE> (default OZON_FETCH_TIMEOUT) — таймаут evaluate по сайту

_SITE_STATS: dict[str, dict] = {s: {"attempts": 0, "ok": 0, "blocked": 0,
                                    "captcha": 0, "timeout": 0,
                                    "seconds_total": 0.0, "tab_waits": 0}
                                for s in ("ozon", "avito", "yandex")}
_site_locks: dict[str, asyncio.Lock] = {}
_tab_sem: asyncio.Semaphore | None = None


def _st(site: str) -> dict:
    st = _SITE_STATS.get(site)
    if st is None:
        st = _SITE_STATS[site] = {"attempts": 0, "ok": 0, "blocked": 0,
                                  "captcha": 0, "timeout": 0,
                                  "seconds_total": 0.0, "tab_waits": 0}
    return st


def _per_site_locks_enabled() -> bool:
    return bool(getattr(config, "RELAY_PER_SITE_LOCKS", True))


def _site_lock(site: str) -> asyncio.Lock:
    lock = _site_locks.get(site)
    if lock is None:
        lock = _site_locks[site] = asyncio.Lock()
    return lock


def _tab_semaphore() -> asyncio.Semaphore:
    global _tab_sem
    if _tab_sem is None:
        cap = int(getattr(config, "RELAY_MAX_TABS", 3))
        _tab_sem = asyncio.Semaphore(max(1, cap))
    return _tab_sem


def _site_timeout(site: str) -> float:
    return float(getattr(config, f"RELAY_SITE_TIMEOUT_{site.upper()}",
                         config.OZON_FETCH_TIMEOUT))


def relay_stats() -> dict:
    """Снимок метрик по сайтам (копии; внутренние счётчики не отдаём)."""
    out: dict = {}
    for site, st in _SITE_STATS.items():
        a = st["attempts"]
        out[site] = {"attempts": a, "ok": st["ok"], "blocked": st["blocked"],
                     "captcha": st["captcha"], "timeout": st["timeout"],
                     "avg_seconds": round(st["seconds_total"] / a, 2)
                     if a else 0.0,
                     "tab_waits": st["tab_waits"]}
    out["_meta"] = {"per_site_locks": _per_site_locks_enabled(),
                    "max_tabs": int(getattr(config, "RELAY_MAX_TABS", 3)),
                    "open_tabs": len(_tabs)}
    return out


def relay_stats_reset() -> None:
    for st in _SITE_STATS.values():
        st.update({"attempts": 0, "ok": 0, "blocked": 0, "captcha": 0,
                   "timeout": 0, "seconds_total": 0.0, "tab_waits": 0})


# ---------------- Edge / CDP ----------------

def _kill_edge_tree() -> None:
    """Закрыть Edge релея по профилю (launcher-pid может умереть раньше браузера)."""
    if os.name == "nt":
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
    else:
        # Linux (докер на srv): powershell/taskkill нет — убиваем по маркеру
        # профиля и по pid-файлу, иначе осиротевший chromium держит CDP-порт.
        try:
            subprocess.run(["pkill", "-9", "-f", "edge-relay-profile"],
                           capture_output=True, timeout=30)
        except Exception as e:
            log.warning("kill edge (profile) failed: %s", e)
        # 23.12.2026: не бьём PID из pid-файла вслепую — после пересоздания
        # контейнера он может принадлежать чужому процессу. Только chromium
        # с нашим профилем relay.
        try:
            pid = int(EDGE_PID_FILE.read_text(encoding="ascii").strip())
            cmd = ""
            if pid > 0 and pid != os.getpid():
                try:
                    cmd = Path(f"/proc/{pid}/cmdline").read_bytes() \
                        .replace(b"\x00", b" ").decode("utf-8", "replace")
                except OSError:
                    cmd = ""
            if "edge-relay-profile" in cmd and (
                    "chromium" in cmd or "chrome" in cmd
                    or "edge" in cmd.lower()):
                subprocess.run(["kill", "-9", str(pid)], capture_output=True,
                               timeout=15)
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
    if os.name != "nt":
        # chromium под root в контейнере без этого не стартует (zygote)
        cmd.insert(1, "--no-sandbox")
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
        if site == "yandex" and "market.yandex.ru" in u:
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
            _tabs.clear()  # после рестарта Edge все сессии вкладок мертвы
            await _drop_cdp()
            _kill_edge_tree()
        if _cdp is not None:
            try:
                await _cdp.send("Browser.getVersion", timeout=5)
                return
            except Exception as e:
                log.warning("CDP не отвечает (%s) — перезапускаю Edge",
                            type(e).__name__)
                _tabs.clear()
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
        session_id=tab["session_id"], timeout=_site_timeout(site),
    )
    val = r.get("result", {}).get("value")
    if not val:
        raise RuntimeError("пустой результат evaluate")
    return json.loads(val)


async def _renavigate(site: str) -> None:
    tab = _tabs.get(site)
    home = {"ozon": OZON_HOME, "avito": AVITO_HOME,
            "yandex": YANDEX_HOME}.get(site, OZON_HOME)
    if not tab:
        return
    try:
        await _cdp.send("Page.navigate", {"url": home},
                        session_id=tab["session_id"])
    except Exception as e:
        log.warning("renavigate %s: %s", site, e)
        _tabs.pop(site, None)


async def fetch_site(site: str, path: str) -> dict:
    """Публичный вход (сигнатура прежняя).

    wave 35: один сайт — строго последовательно (пер-site лок), разные
    сайты — параллельно; сверху глобальный кап на одновременные вкладки
    (RELAY_MAX_TABS).
    """
    lock = _site_lock(site) if _per_site_locks_enabled() else _tab_lock
    t0 = time.monotonic()
    async with lock:
        sem = _tab_semaphore()
        tw = time.monotonic()
        async with sem:
            st = _st(site)
            st["tab_waits"] += time.monotonic() - tw
            res = await _fetch_site_locked(site, path)
            st["seconds_total"] += time.monotonic() - t0
            return res


async def _fetch_site_locked(site: str, path: str) -> dict:
    st = _st(site)
    st["attempts"] += 1
    timeout = _site_timeout(site)
    for attempt in (1, 2):
        await _ensure_ready()
        tab = _tabs.get(site)
        if not tab:
            await _ensure_ready(force=True)
            tab = _tabs.get(site)
        try:
            res = await _evaluate_fetch(tab, site, path)
        except asyncio.TimeoutError:
            st["timeout"] += 1
            log.warning("timeout %s: fetch %s… > %.0fs (попытка %d)",
                        site, path[:50], timeout, attempt)
            await _ensure_ready(force=True)
            continue
        except Exception as e:
            log.warning("fetch %s %s…: %s — перезапуск Edge", site, path[:50], e)
            await _ensure_ready(force=True)
            continue
        if not _is_blocked(site, res):
            st["ok"] += 1
            return {"ok": True, "status": int(res.get("status") or 0),
                    "body": str(res.get("body") or "")}
        log.warning("blocked %s status=%s (попытка %d) — re-navigate",
                    site, res.get("status"), attempt)
        await _renavigate(site)
        await asyncio.sleep(10 if site == "ozon" else 6)
    st["blocked"] += 1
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

async def _edge_alive() -> bool:
    """Живой ли браузер: /json/version отвечает. Не зависит от WS-локов CDP."""
    try:
        async with aiohttp.ClientSession() as c:
            async with c.get(
                f"http://127.0.0.1:{config.RELAY_CDP_PORT}/json/version",
                timeout=aiohttp.ClientTimeout(total=3),
            ) as r:
                return r.status == 200
    except Exception:
        return False


async def handle_health(request: web.Request) -> web.Response:
    ok = False
    try:
        if _cdp is not None:
            await _cdp.send("Browser.getVersion", timeout=3)
            ok = True
    except Exception:
        ok = False
    return web.json_response({"ok": ok, "edge": await _edge_alive(),
                              "tabs": sorted(_tabs)})


YANDEX_CAPTCHA_JS = r"""(function(){
  var b=document.querySelector('.CheckboxCaptcha-Button, input.CheckboxCaptcha-Button');
  if(!b) return null;
  var r=b.getBoundingClientRect();
  if(r.width<5||r.height<5) return null;
  return JSON.stringify({x:Math.round(r.x+r.width/2),
                         y:Math.round(r.y+r.height/2)});
})()"""


async def _try_solve_yandex_captcha(tab: dict) -> bool:
    """SmartCaptcha-чекбокс: клик как мышью. True, если страница отпустила."""
    try:
        r = await _cdp.send("Runtime.evaluate",
                            {"expression": YANDEX_CAPTCHA_JS,
                             "returnByValue": True},
                            session_id=tab["session_id"], timeout=15)
        val = r.get("result", {}).get("value")
        if not val:
            return False
        pos = json.loads(val)
        x, y = int(pos["x"]), int(pos["y"])
        await _cdp.send("Input.dispatchMouseEvent",
                        {"type": "mouseMoved", "x": x - 30, "y": y - 20},
                        session_id=tab["session_id"], timeout=15)
        await asyncio.sleep(0.3)
        await _cdp.send("Input.dispatchMouseEvent",
                        {"type": "mouseMoved", "x": x, "y": y},
                        session_id=tab["session_id"], timeout=15)
        await asyncio.sleep(0.2)
        await _cdp.send("Input.dispatchMouseEvent",
                        {"type": "mousePressed", "x": x, "y": y,
                         "button": "left", "clickCount": 1},
                        session_id=tab["session_id"], timeout=15)
        await asyncio.sleep(0.12)
        await _cdp.send("Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": x, "y": y,
                         "button": "left", "clickCount": 1},
                        session_id=tab["session_id"], timeout=15)
        # Не фиксированное ожидание: опрашиваем титул до 10 с (обычно
        # отпускает за 2–4 с; медленный путь — редирект после проверки).
        for _ in range(5):
            await asyncio.sleep(2)
            r2 = await _cdp.send("Runtime.evaluate",
                                 {"expression": "document.title",
                                  "returnByValue": True},
                                 session_id=tab["session_id"], timeout=15)
            title = str(r2.get("result", {}).get("value") or "")
            if "робот" not in title.lower():
                return True
        return False
    except Exception as e:
        log.warning("yandex captcha: %s", e)
        return False


def cookie_payload(raw, page_url) -> list[dict]:
    """Собрать список куки из тела запроса для применения в браузере.

    Чистая функция (браузер не трогает) и не бросает исключений ни при каких
    входах. Возвращает элементы для CDP Network.setCookie: {"name","value","url"}
    либо {"name","value","domain","path"}. Пустой/не-dict raw → [].
    """
    out: list[dict] = []
    if not isinstance(raw, dict) or not raw:
        return out
    url_str = ""
    host = ""
    if isinstance(page_url, str):
        url_str = page_url.strip()
        if url_str:
            try:
                host = urlsplit(url_str).netloc.split(":")[0]
            except Exception:
                host = ""
    for name, value in raw.items():
        if len(out) >= 100:
            break
        try:
            n = str(name)
            v = str(value)
        except Exception:
            continue
        if not n or not v:
            continue
        if any(ch in v for ch in ("\r", "\n", "\t")):
            continue
        if url_str and host:
            out.append({"name": n, "value": v, "url": url_str})
        elif host:
            out.append({"name": n, "value": v, "domain": host, "path": "/"})
        else:
            continue
    return out


async def _apply_dom_cookies(tab: dict, payload: list[dict]) -> None:
    """Подставить куки в браузер через CDP (Network.setCookie) до загрузки.

    Один запрос на куку; url-форма либо domain+path — как собрал cookie_payload.
    Ошибки навешивает вызывающий (фолбэк: работаем без куки).
    """
    # Network.setCookie надёжнее вызывать при включённом домене Network этой
    # сессии; в остальном релей домены не включает, поэтому включаем здесь и
    # best-effort: не включился — всё равно пробуем ставить куки.
    try:
        await _cdp.send("Network.enable", {},
                        session_id=tab["session_id"], timeout=15)
    except Exception as e:
        log.info("relay: Network.enable не сработал (%s)", e)
    for c in payload:
        params = {"name": c["name"], "value": c["value"]}
        if "url" in c:
            params["url"] = c["url"]
        else:
            params["domain"] = c["domain"]
            params["path"] = c["path"]
        await _cdp.send("Network.setCookie", params,
                        session_id=tab["session_id"], timeout=15)


async def dom_site(site: str, url: str, js: str, wait_ms: int,
                   cookies: list[dict] | None = None) -> dict:
    """Навигация вкладки на url + выполнение JS в отрисованном DOM.

    wave 35: per-site лок (один сайт последовательно, разные — параллельно)
    + глобальный кап вкладок RELAY_MAX_TABS. Сигнатура прежняя.
    """
    lock = _site_lock(site) if _per_site_locks_enabled() else _tab_lock
    t0 = time.monotonic()
    async with lock:
        sem = _tab_semaphore()
        tw = time.monotonic()
        async with sem:
            st = _st(site)
            st["tab_waits"] += time.monotonic() - tw
            res = await _dom_site_locked(site, url, js, wait_ms, cookies)
            st["seconds_total"] += time.monotonic() - t0
            return res


async def _dom_site_locked(site: str, url: str, js: str, wait_ms: int,
                           cookies: list[dict] | None) -> dict:
    st = _st(site)
    st["attempts"] += 1
    for attempt in (1, 2):
        await _ensure_ready()
        tab = _tabs.get(site)
        fresh = False
        if site == "yandex":
            # Вкладка ленивая; после любого рестарта Edge её сессия мертва.
            # Перепривязываемся каждый раз (getTargets → attach), чтобы не
            # ловить «Session with given id not found» и не рестартить Edge.
            try:
                fresh = await _ensure_tab("yandex", url)
            except Exception as e:
                log.warning("yandex tab: %s", e)
            tab = _tabs.get("yandex")
            if fresh and tab:
                await asyncio.sleep(max(3.0, wait_ms / 1000.0))
        if not tab:
            await _ensure_ready(force=True)
            tab = _tabs.get(site)
            if not tab:
                return {"ok": False, "error": "no tab"}
        if cookies:
            try:
                await _apply_dom_cookies(tab, cookies)
            except Exception as e:
                log.warning("не удалось применить куки (%s)", e)
        try:
            if not fresh:
                await _cdp.send("Page.navigate", {"url": url},
                                session_id=tab["session_id"], timeout=45)
                await asyncio.sleep(max(1.0, wait_ms / 1000.0))
            r = await _cdp.send(
                "Runtime.evaluate",
                {"expression": js, "awaitPromise": True,
                 "returnByValue": True},
                session_id=tab["session_id"], timeout=30)
        except asyncio.TimeoutError:
            st["timeout"] += 1
            log.warning("timeout %s: dom eval %s… > 30s (попытка %d)",
                        site, url[:80], attempt)
            await _ensure_ready(force=True)
            continue
        except Exception as e:
            log.warning("dom eval %s: %s — рестарт Edge", site, e)
            await _ensure_ready(force=True)
            continue
        val = r.get("result", {}).get("value")
        if site == "yandex" and val and '"captcha":true' in str(val):
            st["captcha"] += 1
            log.warning("captcha %s: SmartCaptcha — пробую чекбокс (попытка %d)",
                        site, attempt)
            if await _try_solve_yandex_captcha(tab):
                r = await _cdp.send(
                    "Runtime.evaluate",
                    {"expression": js, "awaitPromise": True,
                     "returnByValue": True},
                    session_id=tab["session_id"], timeout=30)
                val = r.get("result", {}).get("value")
            if val and '"captcha":true' in str(val):
                # Чекбокс не помог — не возвращаем отказ сразу: второй
                # заход делает перенавигацию, с прогретыми куки сессии
                # SmartCaptcha часто отпускает со второго раза.
                log.warning("captcha %s: капча осталась — второй заход "
                            "с перенавигацией", site)
                await asyncio.sleep(3)
                continue
        if val is not None:
            st["ok"] += 1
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
               or url.startswith("https://www.ozon.ru/")
               or url.startswith("https://market.yandex.ru/"))
    if not allowed or not js:
        return web.json_response({"ok": False, "error": "bad args"}, status=400)
    if "avito.ru" in url:
        site = "avito"
    elif "market.yandex.ru" in url:
        site = "yandex"
    else:
        site = "ozon"
    cookies = cookie_payload(body.get("cookies"), url)
    res = await dom_site(site, url, js, wait_ms, cookies)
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


async def handle_stats(request: web.Request) -> web.Response:
    """Снимок метрик релея для панели: GET /stats → relay_stats()."""
    return web.json_response(relay_stats())


async def _supervisor() -> None:
    last_jar = 0.0
    while True:
        try:
            if _cdp is not None and not await _edge_alive():
                log.warning("Edge-релей не отвечает — перезапуск")
                await _ensure_ready(force=True)
            else:
                await _ensure_ready()
            if time.time() - last_jar > AVITO_JAR_INTERVAL:
                await refresh_avito_jar()
                last_jar = time.time()
        except Exception as e:
            log.error("supervisor: %s", e)
            await _drop_cdp()
        await asyncio.sleep(60)


def _build_app() -> web.Application:
    """HTTP-роуты релея (вынесено из main для selftest'ов; поведение то же)."""
    app = web.Application()
    app.router.add_get("/healthz", handle_health)
    app.router.add_get("/fetch", handle_fetch)
    app.router.add_get("/stats", handle_stats)
    app.router.add_post("/dom", handle_dom)
    return app


async def main() -> None:
    global _SUPERVISOR_TASK
    PID_FILE.write_text(str(os.getpid()), encoding="ascii")
    app = _build_app()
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