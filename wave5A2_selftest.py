# -*- coding: utf-8 -*-
r"""Самотест волны 5A2: релей применяет необязательные куки из тела /dom.

Тестируется ТОЛЬКО чистая функция relay.cookie_payload (браузер не запускается):
форма элементов (url либо domain+path), отбрасывание пустых/битых значений,
защита от управляющих символов, лимит 100 и отсутствие мутации входа.

Запуск: python wave5A2_selftest.py   (в корне проекта)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import relay          # noqa: E402

FAILS: list[str] = []
TRACE: list[str] = []
URL = "https://market.yandex.ru/search?text=ноутбук"


def say(line: str = "") -> None:
    TRACE.append(line)
    print(line)


def check(name: str, ok: bool, detail: str = "") -> None:
    say(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


# ---------------- кейс 1: нет поля ----------------

def case_no_field():
    say("== кейс 1: нет поля cookies (None) → [] ==")
    got = relay.cookie_payload(None, URL)
    check("cookie_payload(None, url) == []", got == [], str(got))


# ---------------- кейс 2: пустой dict ----------------

def case_empty_dict():
    say("== кейс 2: пустой dict → [] ==")
    got = relay.cookie_payload({}, URL)
    check("cookie_payload({}, url) == []", got == [], str(got))


# ---------------- кейс 3: normal dict + url ----------------

def case_normal_dict():
    say("== кейс 3: normal dict + url → элементы с url ==")
    raw = {"yandexuid": "123456", "session_id": "abc"}
    got = relay.cookie_payload(raw, URL)
    check("две куки", len(got) == 2, str(got))
    check("каждая с ключом url == page_url",
          all(c.get("url") == URL for c in got), str(got))
    check("name/value сохранены",
          {c["name"]: c["value"] for c in got}
          == {"yandexuid": "123456", "session_id": "abc"}, str(got))
    check("ровно ключи {name,value,url}, без лишних",
          all(set(c) == {"name", "value", "url"} for c in got), str(got))


# ---------------- кейс 4: url без схемы/битая ----------------

def case_broken_url():
    say("== кейс 4: url без схемы/битая → domain+path либо отбрасывание, "
        "без исключения ==")
    for bad in ("market.yandex.ru/product", "not a url", "", None, 123):
        try:
            got = relay.cookie_payload({"a": "1"}, bad)
            # каждый элемент либо url-форма, либо domain+path; без мусора
            ok = isinstance(got, list) and all(
                ("url" in c) or ("domain" in c and "path" in c and
                                 c["path"] == "/")
                for c in got)
            # для битого/пустого url не должно возникать url-формы
            no_url_form = all("url" not in c for c in got)
            check(f"битый url {bad!r}: без исключения, элементы корректны",
                  ok and no_url_form, str(got))
        except Exception as e:
            check(f"битый url {bad!r}: без исключения", False, repr(e))


# ---------------- кейс 5: пустое имя / пустое значение ----------------

def case_empty_name_value():
    say("== кейс 5: пустое имя / пустое значение → отброшены ==")
    raw = {"": "v", "a": "", "ok": "yes"}
    got = relay.cookie_payload(raw, URL)
    check("осталась только непустая пара 'ok'",
          len(got) == 1 and got[0]["name"] == "ok" and got[0]["value"] == "yes",
          str(got))


# ---------------- кейс 6: значение с управляющими символами ----------------

def case_control_chars():
    say("== кейс 6: значение с \\r\\n → отброшено целиком ==")
    raw = {"evil": "a\r\nInjected: 1", "tabbed": "x\ty", "good": "b"}
    got = relay.cookie_payload(raw, URL)
    check("значения с \\r, \\n, \\t отброшены, остался только 'good'",
          len(got) == 1 and got[0]["name"] == "good", str(got))


# ---------------- кейс 7: не-dict ----------------

def case_non_dict():
    say("== кейс 7: не-dict (строка/список/число/bool) → [] ==")
    for bad in ("a=1; b=2", [{"name": "x", "value": "y"}], 42, 3.14, True):
        got = relay.cookie_payload(bad, URL)
        check(f"не-dict {type(bad).__name__} → []", got == [], str(got))


# ---------------- кейс 8: лимит 100 ----------------

def case_limit():
    say("== кейс 8: 150 куки → вернулось 100 ==")
    raw = {f"c{i}": f"v{i}" for i in range(150)}
    got = relay.cookie_payload(raw, URL)
    check("150 → ровно 100", len(got) == 100, str(len(got)))


# ---------------- кейс 9: регрессия — вход не мутируется ----------------

def case_no_mutation():
    say("== кейс 9: регрессия — функция не мутирует входной dict ==")
    raw = {"a": "1", "b": "2", "": "x", "c": "p\r\nq"}
    snapshot = dict(raw)
    relay.cookie_payload(raw, URL)
    check("входной dict не изменён", raw == snapshot,
          f"{raw!r} != {snapshot!r}")


def main():
    case_no_field()
    case_empty_dict()
    case_normal_dict()
    case_broken_url()
    case_empty_name_value()
    case_control_chars()
    case_non_dict()
    case_limit()
    case_no_mutation()
    say()
    say(f"ИТОГ: {len(FAILS)} падений"
        + (": " + ", ".join(FAILS) if FAILS else ""))
    with open("wave5A2_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(TRACE) + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())