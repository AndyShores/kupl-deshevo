# -*- coding: utf-8 -*-
r"""Самотест волны 35: per-site конкурентность релея + метрики.

OFFLINE: браузер и сеть не запускаются — relay._cdp подменяется фейком,
asyncio.sleep внутри relay — no-op, _ensure_ready/_renavigate/_ensure_tab/
_try_solve_yandex_captcha — заглушки. Проверяются:
  1. два разных сайта исполняются параллельно (нет взаимного ожидания);
  2. один сайт строго последователен;
  3. глобальный кап вкладок RELAY_MAX_TABS соблюдается;
  4. RELAY_PER_SITE_LOCKS=False → прежнее глобальное поведение;
  5. счётчики relay_stats() (attempts/ok/blocked/captcha/timeout/avg/tab_waits);
  6. block-путь: renavigate x2, тот же выход {"ok": False, "error": "blocked"};
  7. timeout-путь: счётчик timeout, renavigate x2 сохранён;
  8. публичные сигнатуры fetch_site/dom_site/cookie_payload не изменились;
  9. клуб RELAY_SITE_TIMEOUT_<SITE> читается через getattr(config, ...).

Запуск: python wave35_selftest.py   (в корне проекта)
"""
import asyncio
import inspect
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
import relay   # noqa: E402

FAILS: list[str] = []
TRACE: list[str] = []

_REAL_SLEEP = asyncio.sleep
_ORIG_ASYNCIO = relay.asyncio
_ORIG_ENSURE_READY = relay._ensure_ready
_ORIG_RENAVIGATE = relay._renavigate
_ORIG_ENSURE_TAB = relay._ensure_tab
_ORIG_SOLVE_CAPTCHA = relay._try_solve_yandex_captcha
_ORIG_CDP = relay._cdp
_ORIG_TABS = dict(relay._tabs)

TAB_SESSIONS = {"ozon": "sid-ozon", "avito": "sid-avito",
                "yandex": "sid-yandex"}


def say(line: str = "") -> None:
    TRACE.append(line)
    print(line)


def check(name: str, ok: bool, detail: str = "") -> None:
    say(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


# ---------------- фейки ----------------

class FakeAsyncio:
    """asyncio-шим для relay: реальные Lock/Semaphore/TimeoutError, sleep — no-op."""
    Lock = asyncio.Lock
    Semaphore = asyncio.Semaphore
    TimeoutError = asyncio.TimeoutError

    @staticmethod
    async def sleep(seconds):  # noqa: ARG004
        await _REAL_SLEEP(0)


class FakeCdp:
    """Фейк Cdp: Runtime.evaluate возвращает значения из очереди по сайту."""

    def __init__(self, values: dict[str, list[str]], delay: float = 0.15,
                 timeout_error: bool = False):
        self.values = {s: list(v) for s, v in values.items()}
        self.delay = delay
        self.timeout_error = timeout_error
        self.inflight = 0
        self.max_inflight = 0
        self.methods: list[str] = []

    def _site_for(self, session_id):
        return session_id.rsplit("-", 1)[-1] if session_id else "ozon"

    async def send(self, method, params=None, session_id=None, timeout=45.0):
        self.methods.append(method)
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await _REAL_SLEEP(self.delay)
            if self.timeout_error:
                raise asyncio.TimeoutError("fake CDP timeout")
            if method == "Runtime.evaluate":
                site = self._site_for(session_id)
                q = self.values.get(site) or self.values.get("ozon") or ["{}"]
                val = q.pop(0) if len(q) > 1 else q[0]
                return {"result": {"value": val}}
            return {}
        finally:
            self.inflight -= 1


async def _noop(*_a, **_k):
    return None


def setup(cdp: FakeCdp, renavigate_counter: list | None = None,
          solve_captcha=None) -> None:
    relay.asyncio = FakeAsyncio
    relay._cdp = cdp
    relay._tabs = {s: {"target_id": f"t-{s}", "session_id": sid}
                   for s, sid in TAB_SESSIONS.items()}
    relay._site_locks.clear()
    relay._tab_sem = None
    relay._ensure_ready = _noop
    relay._ensure_tab = _noop
    if renavigate_counter is None:
        relay._renavigate = _noop
    else:
        async def _ren(site):
            renavigate_counter.append(site)
        relay._renavigate = _ren
    relay._try_solve_yandex_captcha = solve_captcha or _noop
    relay.relay_stats_reset()


def teardown() -> None:
    relay.asyncio = _ORIG_ASYNCIO
    relay._cdp = _ORIG_CDP
    relay._tabs = _ORIG_TABS
    relay._ensure_ready = _ORIG_ENSURE_READY
    relay._renavigate = _ORIG_RENAVIGATE
    relay._ensure_tab = _ORIG_ENSURE_TAB
    relay._try_solve_yandex_captcha = _ORIG_SOLVE_CAPTCHA
    relay._site_locks.clear()
    relay._tab_sem = None


OK_OZON = json.dumps({"status": 200, "body": '{"widgetStates":1,"layout":2}'})
BLOCKED = json.dumps({"status": 403, "body": "Доступ ограничен"})


# ---------------- кейсы ----------------

def case_signatures():
    say("== кейс 1: публичные сигнатуры не изменились ==")
    f = inspect.signature(relay.fetch_site)
    check("fetch_site(site, path)",
          list(f.parameters) == ["site", "path"], str(f))
    d = inspect.signature(relay.dom_site)
    check("dom_site(site, url, js, wait_ms, cookies=None)",
          list(d.parameters) == ["site", "url", "js", "wait_ms", "cookies"]
          and d.parameters["cookies"].default is None, str(d))
    c = inspect.signature(relay.cookie_payload)
    check("cookie_payload(raw, page_url)",
          list(c.parameters) == ["raw", "page_url"], str(c))


def case_cross_site_concurrency():
    say("== кейс 2: два разных сайта исполняются параллельно ==")
    asyncio.run(_run_pair("ozon", "avito"))


async def _run_pair(s1, s2):
    cdp = FakeCdp({s1: [OK_OZON], s2: [OK_OZON]})
    setup(cdp)
    try:
        r1, r2 = await asyncio.gather(relay.fetch_site(s1, "/a"),
                                      relay.fetch_site(s2, "/b"))
        check("оба ответа ok", r1["ok"] and r2["ok"], f"{r1} {r2}")
        check("реальный параллелизм (max_inflight==2)",
              cdp.max_inflight == 2, f"max_inflight={cdp.max_inflight}")
        st = relay.relay_stats()
        check("stats: ok по каждому сайту",
              st[s1]["ok"] == 1 and st[s2]["ok"] == 1, str(st))
        check("stats: avg_seconds > 0",
              st[s1]["avg_seconds"] > 0 and st[s2]["avg_seconds"] > 0, str(st))
    finally:
        teardown()


def case_same_site_serialized():
    say("== кейс 3: один сайт строго последователен ==")

    async def run():
        cdp = FakeCdp({"ozon": [OK_OZON, OK_OZON]})
        setup(cdp)
        try:
            r1, r2 = await asyncio.gather(relay.fetch_site("ozon", "/a"),
                                          relay.fetch_site("ozon", "/b"))
            check("оба ok", r1["ok"] and r2["ok"], f"{r1} {r2}")
            check("нет параллелизма (max_inflight==1)",
                  cdp.max_inflight == 1, f"max_inflight={cdp.max_inflight}")
        finally:
            teardown()

    asyncio.run(run())


def case_global_lock_fallback():
    say("== кейс 4: RELAY_PER_SITE_LOCKS=False → прежнее глобальное поведение ==")
    saved = getattr(config, "RELAY_PER_SITE_LOCKS", None)
    config.RELAY_PER_SITE_LOCKS = False
    try:
        async def run():
            cdp = FakeCdp({"ozon": [OK_OZON], "avito": [OK_OZON]})
            setup(cdp)
            try:
                await asyncio.gather(relay.fetch_site("ozon", "/a"),
                                     relay.fetch_site("avito", "/b"))
                check("глобальный лок сериализует (max_inflight==1)",
                      cdp.max_inflight == 1, f"max_inflight={cdp.max_inflight}")
            finally:
                teardown()
        asyncio.run(run())
    finally:
        if saved is None:
            del config.RELAY_PER_SITE_LOCKS
        else:
            config.RELAY_PER_SITE_LOCKS = saved


def case_tab_cap():
    say("== кейс 5: глобальный кап RELAY_MAX_TABS=1 ==")
    saved = getattr(config, "RELAY_MAX_TABS", None)
    config.RELAY_MAX_TABS = 1
    try:
        async def run():
            cdp = FakeCdp({"ozon": [OK_OZON], "avito": [OK_OZON]})
            setup(cdp)
            try:
                await asyncio.gather(relay.fetch_site("ozon", "/a"),
                                     relay.fetch_site("avito", "/b"))
                check("кап вкладок соблюдён (max_inflight==1)",
                      cdp.max_inflight == 1, f"max_inflight={cdp.max_inflight}")
            finally:
                teardown()
        asyncio.run(run())
    finally:
        if saved is None:
            del config.RELAY_MAX_TABS
        else:
            config.RELAY_MAX_TABS = saved


def case_block_path():
    say("== кейс 6: block-путь — renavigate x2, прежний выход ==")
    renavigates: list[str] = []

    async def run():
        cdp = FakeCdp({"ozon": [BLOCKED]})
        setup(cdp, renavigate_counter=renavigates)
        try:
            res = await relay.fetch_site("ozon", "/api/x")
            check("выход прежний: {'ok': False, 'error': 'blocked'}",
                  res == {"ok": False, "error": "blocked"}, str(res))
            check("renavigate вызван ровно 2 раза",
                  renavigates == ["ozon", "ozon"], str(renavigates))
            st = relay.relay_stats()
            check("stats: attempts=1, blocked=1, ok=0",
                  st["ozon"]["attempts"] == 1 and st["ozon"]["blocked"] == 1
                  and st["ozon"]["ok"] == 0, str(st["ozon"]))
        finally:
            teardown()

    asyncio.run(run())


def case_timeout_path():
    say("== кейс 7: timeout-путь — счётчик timeout, renavigate x2 сохранён ==")
    renavigates: list[str] = []

    async def run():
        cdp = FakeCdp({"ozon": [BLOCKED]}, timeout_error=True)
        setup(cdp, renavigate_counter=renavigates)
        try:
            res = await relay.fetch_site("ozon", "/api/x")
            check("выход прежний: blocked", res == {"ok": False, "error": "blocked"},
                  str(res))
            st = relay.relay_stats()
            check("stats: timeout=2 (обе попытки), attempts=1",
                  st["ozon"]["timeout"] == 2 and st["ozon"]["attempts"] == 1,
                  str(st["ozon"]))
        finally:
            teardown()

    asyncio.run(run())


def case_yandex_captcha_stats():
    say("== кейс 8: dom_site yandex — captcha-счётчик, после solve ok ==")

    async def solve_ok(tab):
        return True

    async def run():
        cdp = FakeCdp({"yandex": ['{"captcha":true}', '{"items":1}']})
        setup(cdp, solve_captcha=solve_ok)
        try:
            res = await relay.dom_site("yandex", "https://market.yandex.ru/x",
                                       "js", 100)
            check("dom ok после solve", res.get("ok") is True, str(res))
            st = relay.relay_stats()
            check("stats yandex: captcha=1, ok=1, attempts=1",
                  st["yandex"]["captcha"] == 1 and st["yandex"]["ok"] == 1
                  and st["yandex"]["attempts"] == 1, str(st["yandex"]))
        finally:
            teardown()

    asyncio.run(run())


def case_site_timeout_knob():
    say("== кейс 9: клуб RELAY_SITE_TIMEOUT_<SITE> через getattr(config,...) ==")
    saved = getattr(config, "RELAY_SITE_TIMEOUT_OZON", None)
    try:
        config.RELAY_SITE_TIMEOUT_OZON = 12.0
        check("RELAY_SITE_TIMEOUT_OZON=12 → _site_timeout('ozon')==12.0",
              relay._site_timeout("ozon") == 12.0,
              str(relay._site_timeout("ozon")))
        check("дефолт для другого сайта = OZON_FETCH_TIMEOUT",
              relay._site_timeout("avito") == float(config.OZON_FETCH_TIMEOUT),
              str(relay._site_timeout("avito")))
    finally:
        if saved is None:
            del config.RELAY_SITE_TIMEOUT_OZON
        else:
            config.RELAY_SITE_TIMEOUT_OZON = saved


def case_stats_snapshot_shape():
    say("== кейс 10: relay_stats() — форма снимка и reset ==")
    st = relay.relay_stats()
    check("все три сайта присутствуют",
          {"ozon", "avito", "yandex"} <= set(st), str(sorted(st)))
    check("_meta есть", "_meta" in st, str(st.get("_meta")))
    for site in ("ozon", "avito", "yandex"):
        check(f"{site}: ключи метрик",
              set(st[site]) == {"attempts", "ok", "blocked", "captcha",
                                "timeout", "avg_seconds", "tab_waits"},
              str(st[site]))
    relay.relay_stats_reset()
    st2 = relay.relay_stats()
    check("после reset все счётчики нулевые",
          all(st2[s]["attempts"] == 0 and st2[s]["ok"] == 0
              and st2[s]["blocked"] == 0 for s in ("ozon", "avito", "yandex")),
          str(st2))


def main():
    case_signatures()
    case_cross_site_concurrency()
    case_same_site_serialized()
    case_global_lock_fallback()
    case_tab_cap()
    case_block_path()
    case_timeout_path()
    case_yandex_captcha_stats()
    case_site_timeout_knob()
    case_stats_snapshot_shape()
    say()
    say(f"ИТОГ: {len(FAILS)} падений"
        + (": " + ", ".join(FAILS) if FAILS else ""))
    with open("wave35_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(TRACE) + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())