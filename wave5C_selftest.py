# -*- coding: utf-8 -*-
r"""Самотест волны 5C: распознавание share-ссылок Яндекс Маркета
(market.yandex.ru/shared/<код>) и резолв через релей, item() работает по
резолвнутому id. Без сети: yandex_api._relay_dom и кэш БД подменяются мок-значениями.

Запуск: python wave5C_selftest.py   (в корне проекта)
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import store          # noqa: E402
import yandex_api     # noqa: E402

# Кэш БД не трогаем (в тестовой среде таблицы могут не существовать)
store.cache_get = lambda *a, **k: None
store.cache_set = lambda *a, **k: None

SHARE = "https://market.yandex.ru/shared/AbC123xYz9"
FINAL = "https://market.yandex.ru/card/naushnik/7654321"
NORMAL = "https://market.yandex.ru/card/naushnik/123456789"
FAILS: list[str] = []
TRACE: list[str] = []


def say(line: str = "") -> None:
    TRACE.append(line)
    print(line)


def check(name: str, ok: bool, detail: str = "") -> None:
    say(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


def item_json(tid: str = "7654321") -> str:
    """Мок-ответ ITEM_JS на распознанную карточку."""
    return json.dumps({"captcha": False, "id": tid,
                       "title": "Тестовый товар", "price": "1 000 ₽"})


# ---------------- кейсы 1–3: парсер ----------------

def case_url_id():
    say("== кейсы 1–3: url_id как раньше, /shared/ не парсится url_id ==")
    check("кейс 1: /card/<slug>/<id> → id (как раньше)",
          yandex_api.url_id(NORMAL) == "123456789",
          str(yandex_api.url_id(NORMAL)))
    check("кейс 2: /product--<slug>/<id> → id (как раньше)",
          yandex_api.url_id(
              "https://market.yandex.ru/product--naushnik/1234567890123")
          == "1234567890123")
    check("кейс 3: url_id(/shared/...) → None (ожидаемое поведение парсера)",
          yandex_api.url_id(SHARE) is None, str(yandex_api.url_id(SHARE)))
    check("кейс 3: is_share_url(/shared/...) → True",
          yandex_api.is_share_url(SHARE) is True)
    check("кейс 3: is_share_url(/card/...) → False",
          yandex_api.is_share_url(NORMAL) is False)


# ---------------- кейс 4: резолв + item ----------------

async def case_resolve_and_item():
    say("== кейс 4: resolve_share мок-редиректит на карточку; item() находит id ==")
    calls: list[tuple] = []

    async def fake_relay(url, js, wait_ms=9000):
        calls.append((url, js, wait_ms))
        if js == yandex_api.SHARE_RESOLVE_JS:
            return FINAL  # мок: share-ссылка редиректнула на карточку
        return item_json("7654321")

    orig_relay = yandex_api._relay_dom
    yandex_api._relay_dom = fake_relay
    try:
        got = await yandex_api.resolve_share(SHARE)
        check("resolve_share → итоговый URL", got == FINAL, str(got))
        check("ожидание резолва больше обычного ожидания карточки (9000)",
              yandex_api.SHARE_RESOLVE_WAIT_MS > 9000,
              str(yandex_api.SHARE_RESOLVE_WAIT_MS))
        check("запрос резолва: share-ссылка + SHARE_RESOLVE_JS + долгое ожидание",
              bool(calls) and calls[0] == (SHARE, yandex_api.SHARE_RESOLVE_JS,
                                           yandex_api.SHARE_RESOLVE_WAIT_MS),
              str(calls[:1]))
        data = await yandex_api.item(SHARE)
        check("item() по share-ссылке → id 7654321",
              data.get("id") == "7654321", str(data.get("id")))
        check("item() сам резолвит ссылку и берёт карточку по резолвнутому URL",
              len(calls) == 3
              and calls[1] == (SHARE, yandex_api.SHARE_RESOLVE_JS,
                               yandex_api.SHARE_RESOLVE_WAIT_MS)
              and calls[2][0] == FINAL
              and calls[2][1] != yandex_api.SHARE_RESOLVE_JS,
              str([(c[0], c[2]) for c in calls]))
        check("item(): url в результате — резолвнутый URL",
              data.get("url") == FINAL, str(data.get("url")))
    finally:
        yandex_api._relay_dom = orig_relay


# ---------------- кейс 5: ответ без id ----------------

async def case_resolve_no_id():
    say("== кейс 5: ответ релея без id / пустой → None ==")
    orig_relay = yandex_api._relay_dom

    async def no_id_relay(url, js, wait_ms=9000):
        return "https://market.yandex.ru/"

    async def empty_relay(url, js, wait_ms=9000):
        return ""

    try:
        yandex_api._relay_dom = no_id_relay
        got = await yandex_api.resolve_share(SHARE)
        check("итоговый URL без id → None", got is None, str(got))
        yandex_api._relay_dom = empty_relay
        got = await yandex_api.resolve_share(SHARE)
        check("пустой ответ релея → None", got is None, str(got))
    finally:
        yandex_api._relay_dom = orig_relay


# ---------------- кейс 6: исключение релея ----------------

async def case_resolve_error():
    say("== кейс 6: релей бросает исключение → resolve_share возвращает None и не бросает ==")
    orig_relay = yandex_api._relay_dom

    async def err_relay(url, js, wait_ms=9000):
        raise yandex_api.YandexError("релей недоступен (тест)")

    yandex_api._relay_dom = err_relay
    try:
        got = await yandex_api.resolve_share(SHARE)
        check("YandexError → None (исключение наружу не уходит)",
              got is None, str(got))
    except Exception as e:
        check("YandexError → None (исключение наружу не уходит)", False, repr(e))
    finally:
        yandex_api._relay_dom = orig_relay


# ---------------- кейс 7: обычная ссылка не уходит в резолв ----------------

async def case_normal_no_resolve():
    say("== кейс 7: обычная ссылка НЕ уходит в resolve_share ==")
    calls: list[tuple] = []

    async def fake_relay(url, js, wait_ms=9000):
        calls.append((url, js, wait_ms))
        return item_json("123456789")

    orig_relay = yandex_api._relay_dom
    yandex_api._relay_dom = fake_relay
    try:
        data = await yandex_api.item(NORMAL)
        check("item() по обычной ссылке работает как раньше",
              data.get("id") == "123456789", str(data.get("id")))
        check("релей вызван ровно один раз (вызова резолва НЕТ)",
              len(calls) == 1 and calls[0][1] != yandex_api.SHARE_RESOLVE_JS,
              str(len(calls)))
    finally:
        yandex_api._relay_dom = orig_relay


# ---------------- кейс 8: регрессия — пустой/мусорный ввод ----------------

async def case_regression():
    say("== кейс 8: пустой/мусорный url → None без исключения ==")
    orig_relay = yandex_api._relay_dom

    async def junk_relay(url, js, wait_ms=9000):
        return "не url"

    yandex_api._relay_dom = junk_relay
    try:
        for bad in ("", "   ", "не ссылка",
                    "https://market.yandex.ru/search?text=x"):
            got = await yandex_api.resolve_share(bad)
            check(f"resolve_share({bad!r}) → None", got is None, str(got))
        for bad in ("", None, 123, "не ссылка"):
            check(f"is_share_url({bad!r}) → False",
                  yandex_api.is_share_url(bad) is False)
    except Exception as e:
        check("пустой/мусорный ввод без исключений", False, repr(e))
    finally:
        yandex_api._relay_dom = orig_relay


async def main():
    case_url_id()
    await case_resolve_and_item()
    await case_resolve_no_id()
    await case_resolve_error()
    await case_normal_no_resolve()
    await case_regression()
    say()
    say(f"ИТОГ: {len(FAILS)} падений"
        + (": " + ", ".join(FAILS) if FAILS else ""))
    with open("wave5C_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(TRACE) + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))