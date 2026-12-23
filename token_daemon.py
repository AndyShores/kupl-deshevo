# -*- coding: utf-8 -*-
"""Пассивный CDP-демон: держит Edge за экраном, снимает куки WB в token.json.

Edge запускается headful (чтобы сам проходил wbaas-челлендж) с окном,
уведённым за экран. Снятие куки — только через raw CDP (Browser.getVersion,
Storage.getCookies, Target/Page.navigate) — без Runtime.enable, иначе
антибот WB засечёт автоматизацию.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import aiohttp

import config
import store

log = logging.getLogger("token_daemon")

PID_FILE = config.PROJECT_DIR / "token_daemon.pid"
EDGE_PID_FILE = config.PROJECT_DIR / "edge.pid"
SEARCH_URL = (config.WB_BASE + "/search?" +
              "appType=1&curr=rub&dest=" + config.WB_DEST + "&spp=30&lang=ru")

_proc: subprocess.Popen | None = None


# ---------------- pid/логи ----------------

def setup_logging() -> None:
    for h in list(logging.root.handlers):
        logging.root.removeHandler(h)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(config.PROJECT_DIR / "token_daemon.log",
                                      encoding="utf-8"),
                  logging.StreamHandler()],
    )


def write_pid() -> None:
    PID_FILE.write_text(str(os.getpid()), encoding="ascii")


def _pid_cmdline(pid: int) -> str:
    """Командная строка процесса Linux (пусто, если процесса нет)."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace")


def _kill_edge_tree() -> None:
    """Закрыть свой Edge по edge.pid (taskkill /T — все дочерние).

    23.12.2026: pid-файл переживает пересоздание контейнера, а PID в новом
    контейнере может достаться другому процессу (в т.ч. самому демону —
    он убивал себя через kill -9 и молчал 5 часов, токен протухал). На
    Linux сначала проверяем, что PID из файла — это chromium с нашим
    профилем, и дополнительно бьём pkill по маркеру профиля.
    """
    try:
        raw = EDGE_PID_FILE.read_text(encoding="ascii").strip()
        pid = int(raw) if raw else 0
    except (OSError, ValueError):
        pid = 0
    marker = str(config.EDGE_PROFILE_DIR)
    try:
        if os.name == "nt":
            if pid > 0 and pid != os.getpid():
                subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=15)
        else:
            try:
                subprocess.run(["pkill", "-9", "-f", marker],
                               capture_output=True, timeout=15)
            except Exception as e:
                log.warning("pkill edge по профилю: %s", e)
            cmd = _pid_cmdline(pid) if pid > 0 and pid != os.getpid() else ""
            if marker in cmd and ("chromium" in cmd or "chrome" in cmd
                                  or "edge" in cmd.lower()):
                subprocess.run(["kill", "-9", str(pid)], capture_output=True,
                               timeout=15)
    except Exception as e:
        log.warning("taskkill edge failed: %s", e)
    EDGE_PID_FILE.unlink(missing_ok=True)


def start_edge() -> None:
    global _proc
    if _proc is not None and _proc.poll() is None:
        return
    config.ensure_dirs()
    _kill_edge_tree()  # на случай осиротевшего от прошлого запуска
    cmd = [
        config.EDGE_EXE,
        f"--remote-debugging-port={config.CDP_PORT}",
        f"--user-data-dir={config.EDGE_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-position=-32000,-32000",
        SEARCH_URL,
    ]
    if os.name != "nt":
        # chromium под root в контейнере без этого не стартует (zygote)
        cmd.insert(1, "--no-sandbox")
    _proc = subprocess.Popen(cmd)
    EDGE_PID_FILE.write_text(str(_proc.pid), encoding="ascii")
    log.info("Edge запущен, PID %s", _proc.pid)


# ---------------- raw CDP ----------------

class Cdp:
    def __init__(self, ws):
        self.ws = ws
        self._id = 0

    async def send(self, method: str, params: dict | None = None,
                   session_id: str | None = None, timeout: float = 20.0):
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
            # события (Response/Notification) — просто пропускаем


async def open_cdp() -> tuple[aiohttp.ClientSession, Cdp]:
    client = aiohttp.ClientSession()
    ws_url = None
    deadline = time.time() + 40
    while time.time() < deadline:
        try:
            async with client.get(config.CDP_VERSION_URL,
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
                                 max_msg_size=16 * 1024 * 1024)
    return client, Cdp(ws)


async def ensure_page_session(cdp: Cdp) -> str:
    """Найти page-таргет (или создать) и прицепиться с flatten."""
    targets = (await cdp.send("Target.getTargets"))["targetInfos"]
    pages = [t for t in targets if t.get("type") == "page"]
    if pages:
        target_id = pages[0]["targetId"]
    else:
        target_id = (await cdp.send("Target.createTarget",
                                    {"url": SEARCH_URL}))["targetId"]
    res = await cdp.send("Target.attachToTarget",
                         {"targetId": target_id, "flatten": True})
    return res["sessionId"]


async def navigate(cdp: Cdp, session_id: str, url: str) -> None:
    await cdp.send("Page.navigate", {"url": url}, session_id=session_id)
    await asyncio.sleep(8)  # даём JS-челленджу отработать


async def grab(cdp: Cdp) -> dict:
    version = await cdp.send("Browser.getVersion")
    res = await cdp.send("Storage.getCookies")
    cookies = {}
    for c in res.get("cookies", []):
        dom = c.get("domain", "")
        if "wildberries.ru" in dom:
            cookies[c["name"]] = c["value"]
    wbauid = cookies.get("_wbauid")
    token = cookies.get("x_wbaas_token")
    if not wbauid or not token:
        raise RuntimeError(f"нет кук WB (есть: {sorted(cookies)})")
    return {"wbauid": wbauid, "x_wbaas_token": token,
            "ua": version.get("userAgent", config.WB_UA)}


# ---------------- алерт админу через прокси ----------------

async def alert_admin(text: str) -> None:
    # 18.12.2026 (жалоба владельца): в Telegram системные алерты не шлём по
    # умолчанию — пишем только в лог. Включается WB_ADMIN_ALERTS_TELEGRAM=1.
    if not getattr(config, "WB_ADMIN_ALERTS_TELEGRAM", False):
        log.warning("алерт token_daemon (в Telegram отключён): %s", text)
        return
    admin_ids = config.get_admin_ids()
    token = config.get_bot_token()
    if not token or not admin_ids:
        return
    connector = None
    try:
        from aiohttp_socks import ProxyConnector
        connector = ProxyConnector.from_url(config.SOCKS5_PROXY)
    except Exception as e:
        log.warning("нет коннектора прокси: %s", e)
        return
    try:
        async with aiohttp.ClientSession(connector=connector) as s:
            for chat in admin_ids:
                async with s.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat, "text": f"⚠️ WB token_daemon: {text}"},
                    timeout=aiohttp.ClientTimeout(total=15),
                ):
                    pass
    except Exception as e:
        log.warning("алерт админу не дошёл: %s", e)


# ---------------- основной цикл ----------------

async def refresh_once(cdp: Cdp, session_id: str) -> dict:
    await navigate(cdp, session_id, SEARCH_URL)
    data = await grab(cdp)
    store.save_token(data["ua"], data["wbauid"], data["x_wbaas_token"])
    return data


async def main_loop() -> None:
    store.init_db()
    client = cdp = None
    session_id = None
    fails = 0
    alerted = False
    last_refresh = 0.0
    while True:
        try:
            if cdp is None:
                start_edge()
                client, cdp = await open_cdp()
                session_id = await ensure_page_session(cdp)
                log.info("CDP подключён")
            need = store.consume_refresh_flag()
            stale = (time.time() - last_refresh) > config.DAEMON_REFRESH_INTERVAL
            if need or stale or not store.fresh_token():
                data = await refresh_once(cdp, session_id)
                last_refresh = time.time()
                fails = 0
                alerted = False
                log.info("куки обновлены (_wbauid=%s…)", data["wbauid"][:10])
            else:
                # лёгкая пересъёмка: куки могли ротироваться на самой странице;
                # ts НЕ обновляем, если значение не изменилось (иначе протухший
                # токен будет вечно выглядеть свежим)
                try:
                    data = await grab(cdp)
                    cur = store.load_token() or {}
                    if (data["wbauid"], data["x_wbaas_token"]) != \
                            (cur.get("wbauid"), cur.get("x_wbaas_token")):
                        store.save_token(data["ua"], data["wbauid"],
                                         data["x_wbaas_token"])
                except Exception as e:
                    log.debug("пересъёмка куки: %s", e)
        except Exception as e:
            fails += 1
            log.error("цикл демона (фейл %d): %s", fails, e)
            try:
                if client:
                    await client.close()
            except Exception:
                pass
            cdp = None
            client = None
            session_id = None
            if fails >= 3 and not alerted:
                await alert_admin(
                    "3 фейла подряд: Edge/CDP недоступен. Проверь "
                    "token_daemon.log и при надобности удали edge-profile/")
                alerted = True
                await asyncio.sleep(180)  # бэкофф перед новой серией попыток
                fails = 0
        await asyncio.sleep(config.DAEMON_CHECK_INTERVAL)


def _stop(*_a):
    log.info("остановка демона")
    _kill_edge_tree()
    sys.exit(0)


if __name__ == "__main__":
    setup_logging()
    write_pid()
    import signal
    signal.signal(signal.SIGTERM, _stop)
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        _stop()
