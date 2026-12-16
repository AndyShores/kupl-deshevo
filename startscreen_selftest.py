# -*- coding: utf-8 -*-
"""Самотест стартового экрана (16.12.2026).

Проверяет:
  1) стартовое сообщение короткое, с корректным HTML и разворачивающимся
     блоком команд (blockquote expandable, не скрывающий tg-spoiler);
  2) инлайн-кнопки (5 шт., callback_data <= 64 байт) и их обработчики;
  3) cmd_start/cmd_help отправляют новый экран с клавиатурой;
  4) знакомство с городом (первый /start) не сломано;
  5) тексты кнопок «Как это работает», «Примеры», «Команды», «Город»
     не пустые, с корректным HTML; «Город» показывает город пользователя;
  6) обработчик s:* зарегистрирован в main().
"""
import asyncio
import io
import os
import re
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import bot  # noqa: E402

FAILS = []
CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    CHECKS += 1
    if not ok:
        FAILS.append(name)
    print("%-4s %s%s" % ("OK" if ok else "FAIL", name,
                         (" :: " + str(detail)) if detail and not ok else ""))


ALLOWED_TAGS = {"b", "i", "code", "blockquote"}


def html_ok(text):
    """Строгий разбор разрешённых Telegram-HTML тегов."""
    stack = []
    for t in re.findall(r"<[^>]*>", text):
        m = re.fullmatch(r"<(/?)([a-z-]+)(?:\s+([a-z]+))?>", t)
        if not m:
            return False, "плохой тег " + t
        closing, name, attr = m.group(1), m.group(2), m.group(3)
        if name not in ALLOWED_TAGS:
            return False, "неизвестный тег " + t
        if attr and not (name == "blockquote" and attr == "expandable"
                         and not closing):
            return False, "лишний атрибут " + t
        if closing:
            if not stack or stack[-1] != name:
                return False, "несбалансированный " + t
            stack.pop()
        else:
            stack.append(name)
    if stack:
        return False, "не закрыты: " + ",".join(stack)
    no_tags = re.sub(r"<[^>]+>", "", text)
    if "<" in no_tags or ">" in no_tags:
        return False, "сырые угловые скобки"
    if re.search(r"&(?!amp;|lt;|gt;|quot;|#\d+;)", text):
        return False, "сырой амперсанд"
    return True, ""


# --- 1. Главный текст ---
main_visible = bot.START_TEXT.split("<blockquote expandable>")[0]
check("START_TEXT: разворачивающийся блок (blockquote expandable)",
      "<blockquote expandable>" in bot.START_TEXT
      and bot.START_TEXT.rstrip().endswith("</blockquote>"))
check("START_TEXT: скрывающего tg-spoiler нет",
      "<tg-spoiler>" not in bot.START_TEXT)
check("START_TEXT: общий размер <= 1024", len(bot.START_TEXT) <= 1024,
      len(bot.START_TEXT))
check("START_TEXT: видимая часть <= 500", len(main_visible) <= 500,
      len(main_visible))
ok, why = html_ok(bot.START_TEXT)
check("START_TEXT: HTML корректен", ok, why)
for word in ("Wildberries", "Ozon", "Авито", "Яндекс Маркет"):
    check("START_TEXT: упомянут " + word, word in bot.START_TEXT)
for cmd in ("/сравнить", "/цена", "/порог", "/мои_подписки", "/отписаться",
            "/city", "/тариф", "/help"):
    check("START_TEXT: команда " + cmd, cmd in bot.START_TEXT)

# --- 2. Клавиатура ---
kb = bot.start_kb()
rows = kb.inline_keyboard
check("start_kb: 3 ряда", len(rows) == 3, len(rows))
flat = [b for r in rows for b in r]
check("start_kb: 5 кнопок", len(flat) == 5, len(flat))
cbs = [b.callback_data for b in flat]
check("start_kb: callback_data",
      cbs == ["s:how", "s:ex", "s:cmd", "s:city", "s:pct"], cbs)
check("start_kb: callback_data <= 64 байт",
      all(cb and len(cb.encode("utf-8")) <= 64 for cb in cbs))
check("start_kb: подписи не пустые", all((b.text or "").strip() for b in flat))

# --- 3. Тексты кнопок ---
for name, text in (("how", bot.START_HOW_TEXT), ("ex", bot.START_EXAMPLES_TEXT),
                   ("cmd", bot.START_COMMANDS_TEXT)):
    ok, why = html_ok(text)
    check("текст %s: HTML корректен" % name, ok, why)
    check("текст %s: не пустой" % name, 50 <= len(text) <= 1500, len(text))
ok, why = html_ok(bot.START_HOW_TEXT)
check("how: упомянуты 4 площадки и слежка",
      all(w in bot.START_HOW_TEXT for w in ("Wildberries", "Ozon", "Авито",
                                            "Яндекс Маркет", "10%")))
for cmd in ("/сравнить", "/цена", "/порог", "/мои_подписки", "/отписаться",
            "/city", "/тариф", "/help"):
    check("START_COMMANDS_TEXT: " + cmd, cmd in bot.START_COMMANDS_TEXT)


# --- 4. Сценарии с заглушками ---
class _User:
    def __init__(self, uid):
        self.id = uid


class _Msg:
    def __init__(self, uid):
        self.from_user = _User(uid)
        self.sent = []

    async def answer(self, text, **kw):
        self.sent.append((text, kw))


class _Query:
    def __init__(self, uid, data, message):
        self.from_user = _User(uid)
        self.data = data
        self.message = message
        self.answers = 0

    async def answer(self, *a, **k):
        self.answers += 1


def run(coro):
    return asyncio.run(coro)


def main():
    orig = {
        "get": bot.store.user_city_get,
        "asked": bot.store.user_city_asked,
        "ask_set": bot.store.user_city_ask_set,
        "log": bot.store.event_log,
        "pct": bot.store.user_drop_pct_get,
    }
    state = {"city": None, "asked": False, "ask_calls": 0, "events": [],
             "pct": 10.0}

    def city_get(uid):
        return state["city"]

    def city_asked(uid):
        return state["asked"]

    def city_ask_set(uid):
        state["ask_calls"] += 1
        state["asked"] = True

    def event_log(uid, name, **kw):
        state["events"].append((uid, name, kw))

    bot.store.user_city_get = city_get
    bot.store.user_city_asked = city_asked
    bot.store.user_city_ask_set = city_ask_set
    bot.store.event_log = event_log
    bot.store.user_drop_pct_get = lambda uid: state["pct"]
    try:
        # /start: новый пользователь — короткий экран + вопрос о городе
        m = _Msg(1001)
        run(bot.cmd_start(m))
        check("cmd_start: отправлено 2 сообщения (экран + город)",
              len(m.sent) == 2, len(m.sent))
        check("cmd_start: первое — START_TEXT", m.sent[0][0] == bot.START_TEXT)
        check("cmd_start: клавиатура прикреплена",
              isinstance(m.sent[0][1].get("reply_markup"), type(kb)))
        check("cmd_start: parse_mode HTML",
              str(m.sent[0][1].get("parse_mode")) == "HTML")
        check("cmd_start: вопрос о городе задан", state["ask_calls"] == 1
              and "городе" in m.sent[1][0])
        check("cmd_start: событие start записано",
              state["events"] and state["events"][0][1] == "start")

        # /start: город уже известен — только экран, без повторного вопроса
        state["city"], state["asked"], state["ask_calls"] = "Казань", False, 0
        m = _Msg(1002)
        run(bot.cmd_start(m))
        check("cmd_start повторно: 1 сообщение", len(m.sent) == 1)
        check("cmd_start повторно: вопрос о городе не задан",
              state["ask_calls"] == 0)

        # /help — тот же экран с клавиатурой
        m = _Msg(1003)
        run(bot.cmd_help(m))
        check("cmd_help: START_TEXT + клавиатура",
              len(m.sent) == 1 and m.sent[0][0] == bot.START_TEXT
              and isinstance(m.sent[0][1].get("reply_markup"), type(kb)))

        # кнопки
        expect = {
            "s:how": bot.START_HOW_TEXT,
            "s:ex": bot.START_EXAMPLES_TEXT,
            "s:cmd": bot.START_COMMANDS_TEXT,
        }
        for data, text in expect.items():
            msg = _Msg(1004)
            q = _Query(1004, data, msg)
            run(bot.on_start_cb(q))
            check("callback %s: ответ + сообщение" % data,
                  q.answers == 1 and len(msg.sent) == 1
                  and msg.sent[0][0] == text)

        # город: подставляется из store (с экранированием HTML)
        state["city"] = "Санкт-Петербург"
        msg = _Msg(1005)
        q = _Query(1005, "s:city", msg)
        run(bot.on_start_cb(q))
        check("callback s:city: показан город",
              q.answers == 1 and len(msg.sent) == 1
              and "Санкт-Петербург" in msg.sent[0][0]
              and "/city" in msg.sent[0][0])

        # город не задан — DEFAULT_CITY
        state["city"] = None
        msg = _Msg(1006)
        q = _Query(1006, "s:city", msg)
        run(bot.on_start_cb(q))
        check("callback s:city: DEFAULT_CITY при пустом городе",
              len(msg.sent) == 1 and bot.config.DEFAULT_CITY in msg.sent[0][0])

        # экранирование HTML в названии города
        state["city"] = "<script>"
        msg = _Msg(1007)
        q = _Query(1007, "s:city", msg)
        run(bot.on_start_cb(q))
        ok, why = html_ok(msg.sent[0][0]) if msg.sent else (False, "нет текста")
        check("callback s:city: HTML экранирован", ok, why)

        # порог цены: показывается текущий порог пользователя
        state["pct"] = 15.0
        msg = _Msg(1009)
        q = _Query(1009, "s:pct", msg)
        run(bot.on_start_cb(q))
        check("callback s:pct: показан порог 15%",
              q.answers == 1 and len(msg.sent) == 1
              and "15%" in msg.sent[0][0] and "/порог" in msg.sent[0][0])

        # неизвестный callback s:* — просто подтверждаем, ничего не шлём
        msg = _Msg(1008)
        q = _Query(1008, "s:unknown", msg)
        run(bot.on_start_cb(q))
        check("callback s:unknown: без сообщения", q.answers == 1
              and not msg.sent)
    finally:
        bot.store.user_city_get = orig["get"]
        bot.store.user_city_asked = orig["asked"]
        bot.store.user_city_ask_set = orig["ask_set"]
        bot.store.event_log = orig["log"]
        bot.store.user_drop_pct_get = orig["pct"]

    # --- 5. Регистрация обработчика в main() ---
    src = open(os.path.join(REPO, "bot.py"), encoding="utf-8").read()
    check("main: on_start_cb зарегистрирован",
          'dp.callback_query.register(on_start_cb, F.data.startswith("s:"))'
          in src)
    check("main: старый длинный START_TEXT удалён",
          "твой помощник, который не даёт переплачивать" not in src)

    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
