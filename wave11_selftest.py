# -*- coding: utf-8 -*-
"""Волна 11 (17.12.2026, живые тесты): регрессии по найденным дефектам.

A — ложный accessory-отказ (пылесос с «настенное крепление» в хвосте);
C — ложное «брать можно» (мусорные модельные токены, год-версия, Авито б/у);
D — spec_line: стоп-токены объёмов/чипов + подписанная память;
I — дубликат из карточки дешевле → не «остаться на своей»;
J — «исходная карточка» только по точному SKU;
B — нет «по проверке», если проверка не подтвердила; флаги карточки → осторожный итог.
"""
import sys, io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, r"C:\Users\Andy\AppData\Local\Temp\opencode\kupl-dev")
import config  # noqa
import cross  # noqa
import strategies  # noqa
import verdict  # noqa
import bot  # noqa

fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s %s (got=%r want=%r)" % ("OK" if ok else "FAIL", name, got, want))


# --- 24.12.2026: цепочка LLM tesla -> tesla4070 -> fevm ---
check("LLM: цепочка по умолчанию tesla,tesla4070,fevm",
      config.LLM_CHAIN, ["tesla", "tesla4070", "fevm"])
check("LLM: endpoint fevm ведёт на Qwen4-35B-A3B",
      config.LLM_ENDPOINTS["fevm"]["model"],
      "qwen4-35b-a3b-uncensored-ud-q4-k-xl")
# 24.12.2026: .77 — провайдер tesla4070 (бывшее имя scout); старый алиас
# qwen4-bel-scout удалён (404), оба роутера 8081 (.77 и .74) отдают qwen4-bel-iq3.
check("LLM: tesla4070/tesla — алиасы роутера 8081",
      (config.LLM_ENDPOINTS["tesla4070"]["model"], config.LLM_ENDPOINTS["tesla"]["model"]),
      ("qwen4-bel-iq3", "qwen4-bel-iq3"))
check("LLM: fevm-проверка включена и просит убрать иероглифы",
      ("иероглифы" in verdict.REVIEW_SYS_PROMPT), True)
check("LLM: служебные теги чистятся",
      verdict._clean_llm_text("<|end|>текст"), "текст")


# --- A. is_accessory ---
P_VAC = ("Вертикальный пылесос Weissgauff V21 BLDC 280 Turbo Grey, Инверторный "
         "двигатель, Мощность 280 Вт, Турбощётка, Лазерная подсветка, Циклонная "
         "система фильтрации, Настенное крепление, Тихая работа (Weissgauff)")
check("A: пылесос с настенным креплением — не аксессуар",
      strategies.is_accessory(P_VAC), False)
check("A: чехол для ноутбука — аксессуар",
      strategies.is_accessory("Прозрачный накладной чехол для ноутбуков Honor MagicBook X16"), True)
check("A: крышка ноутбука — аксессуар",
      strategies.is_accessory("Крышка ноутбука HONOR MagicBook X16 16 дюймов Серая"), True)
check("A: ноутбук — не аксессуар",
      strategies.is_accessory("Ноутбук Honor MagicBook X16 2026 AMD Ryzen 5 RAM 16 ГБ SSD 512 ГБ"), False)

# --- C/D. model_tokens: мусор убран, реальные модели остались ---
mt = cross.model_tokens("Ноутбук игровой 64ГБ+2TБ 16.7\" 360 Гц для работы и учебы")
check("C: «2TБ» не модель", "2t" in mt, False)
mt = cross.model_tokens("Ноутбук 16 SSD 1024 ГБ OLED144 Win11Pro")
check("D: ssd1024 не модель", "ssd1024" in mt, False)
check("D: oled144 не модель", "oled144" in mt, False)
check("D: win11pro не модель", any(t.startswith("win") for t in mt), False)
mt = cross.model_tokens("Ноутбук Veltron 15.6 Pentium 6500Y RAM 16 SSD 512 Radeon 660M")
check("D: 6500y/660m не модель", ("6500y" in mt or "660m" in mt), False)
check("D: TV-модель OLED55G6RLA сохранена",
      "oled55g6rla" in cross.model_tokens("Телевизор OLED55G6RLA, 55\", Smart TV, 4K"), True)
check("D: смартфонная модель x8s сохранена",
      "x8s" in cross.model_tokens("Смартфон X8s 12ГБ+512ГБ Глобальная Версия Чёрный"), True)

# --- C. _similar: ложные пары отсекаются ---
ASUS_SRC = ('ASUS Vivobook 16 Ноутбук 16", AMD Ryzen 5 3501U, RAM 8 ГБ, SSD 256 ГБ, '
            'AMD Radeon, Без системы, (90NB1A01-M001J0), серебристый, Русская раскладка')
check("C: Vivobook X1652DA ≠ Avito R543 A-9",
      cross._similar(ASUS_SRC, "Ноутбук ASUS Vivobook R543 AMD A-9 RAM8 SSD256"), False)
HONOR_SRC = ('Honor MagicBook X16 2026 Ноутбук 16", AMD Ryzen 5 6600U, RAM 16 ГБ, '
             'SSD 512 ГБ, AMD Radeon 660M, Без системы, (5301AUCR), серый')
check("C: MagicBook X16 2026 ≠ X16 2024",
      cross._similar(HONOR_SRC, "Ноутбук Honor MagicBook X16 2024 16 512 ГБ"), False)
check("C: MagicBook X16 2026 ≡ X16 2026 (та же модель)",
      cross._similar(HONOR_SRC, "Honor MagicBook X16 2026 16/512 ГБ серый"), True)
check("J: JBL Live Buds 4 чёрные ≡ синие (цвет не идентичность)",
      cross._similar("JBL Live Buds 4 Беспроводные наушники, черные",
                     "JBL Live Buds 4 Беспроводные наушники, синие"), True)
check("D: Nike Wildhorse 10 модель найдена",
      "wildhorse10" in cross.model_tokens("Кроссовки Nike Wildhorse 10"), True)

# --- D. spec_line ---
sl = cross.spec_line(HONOR_SRC)
check("D: Honor — без 660m/ssd512 в модели",
      ("660m" in sl or "ssd512" in sl), False)
check("D: память подписана (RAM/накопитель)",
      ("(RAM)" in sl and "накопитель" in sl), True)
sl2 = cross.spec_line("JBL Live Buds 4 Беспроводные наушники, черные")
check("D: JBL Live Buds 4 — модель распознана", "livebuds4" in sl2, True)

# --- J. _inject_source/_is_source: чужой SKU не «исходная карточка» ---
src = {"platform": "ozon", "price_u": 1485100,
       "url": "https://www.ozon.ru/product/jbl-live-beam-4-sinie-6259620241/",
       "title": "JBL Live Beam 4 синие"}
matches = [(1485100, {"title": "JBL Live Beam 4 серебристые",
                      "url": "https://www.ozon.ru/product/jbl-live-beam-4-serebristye-6259618987/"})]
out = cross._inject_source(matches, src, "ozon")
check("J: исходная карточка добавлена в матчи", len(out), 2)
check("J: чужой SKU не помечен исходным",
      cross._is_source({"url": "https://www.ozon.ru/product/x-6259618987/", "price_u": 1485100},
                       src, "ozon"), False)
check("J: свой SKU помечен исходным",
      cross._is_source({"url": "https://www.ozon.ru/product/x-6259620241/", "price_u": 1485100},
                       src, "ozon"), True)

# --- I. compare_summary: дубликат из карточки дешевле ---
offers = [{"platform": "ozon", "label": "Ozon", "price_u": 1731800,
           "is_source": True, "suspicious": False}]
lines = "\n".join(verdict.compare_summary(
    "Кроссовки Nike Wildhorse 10", offers, 1731800,
    own_dup={"label": "Ozon", "platform": "ozon", "price_u": 660400}))
check("I: не «остаться на своей» при дешёвом дубликате",
      "остаться на своей" in lines, False)
check("I: сказано про другого продавца", "другого продавца" in lines, True)

# --- C. Avito б/у: нет «брать можно» ---
off_av = [{"platform": "avito", "label": "Авито", "price_u": 4020000,
           "suspicious": False}]
l_small = "\n".join(verdict.compare_summary("iQOO 16s 8/256", off_av, 4058900))
check("C: Авито −1% — не «брать можно»", "брать можно" in l_small, False)
check("K: Авито −1% — без 🏆 в итоге", "🏆" in l_small, False)
check("K: Авито −1% — без «дешевле на 40 200»",
      "на Авито дешевле на" in l_small, False)
check("K: Авито −1% — сказано «На Авито встречается дешевле»",
      "На Авито встречается дешевле" in l_small, True)
check("K: avito_small_saving True на −1%",
      verdict.avito_small_saving({"platform": "avito", "price_u": 4020000}, 4058900), True)
check("K: avito_small_saving False на −76%",
      verdict.avito_small_saving({"platform": "avito", "price_u": 1000000}, 4213000), False)
off_av2 = [{"platform": "avito", "label": "Авито", "price_u": 1000000,
            "suspicious": False}]
l_big = "\n".join(verdict.compare_summary("ASUS Vivobook 16 X1652DA", off_av2, 4213000))
check("C: Авито −76% — не «брать можно»", "брать можно" in l_big, False)
check("C: Авито — предупреждение про б/у", "б/у" in l_big, True)

# --- B. «по проверке» и осторожность по флагам ---
off_wb = [{"platform": "wb", "label": "Wildberries", "price_u": 1604100,
           "suspicious": False}]
l_nomatch = "\n".join(verdict.compare_summary("Ноутбук игровой 64ГБ+2ТБ", off_wb, 1790700))
check("B: нет «по проверке» без подтверждения LLM", "по проверке" in l_nomatch, False)
off_ok = [{"platform": "wb", "label": "Wildberries", "price_u": 1604100,
           "suspicious": False, "match_ok": True}]
l_ok = "\n".join(verdict.compare_summary("Ноутбук игровой 64ГБ+2ТБ", off_ok, 1790700,
                                         src_flags=["бренд no-name/неизвестен — сверь состав и продавца"]))
check("C: no-name карточка — не «брать можно»", "брать можно" in l_ok, False)
l_ok2 = "\n".join(verdict.compare_summary(
    "Кроссовки Nike Wildhorse 10", [{"platform": "wb", "label": "Wildberries",
                                     "price_u": 1604100, "match_ok": True,
                                     "title": "Nike Wildhorse 10"}], 1790700))
check("B: подтверждённая проверка — «сверены»", "сверены" in l_ok2, True)
l_nomodel = "\n".join(verdict.compare_summary(
    "Наушники беспроводные TOFURA", [{"platform": "wb", "label": "Wildberries",
                                       "price_u": 95400, "match_ok": True}], 107400))
check("K: без модели в карточке — не «модель … сверены»",
      "модель и" in l_nomodel, False)
check("K: без модели — «название и характеристики сверены»",
      "название и" in l_nomodel, True)

# --- H. risk_flags: без дубля, склонение ---
fl = bot.risk_flags("Honor", 5.0, 3)
check("H: дубль предупреждений убран", len([f for f in fl if "отзыв" in f]), 1)
check("H: склонение «при 3 отзывах»", "3 отзывах" in fl[0], True)
check("K: risk_flags без «при всего»", "всего" in fl[0], False)
fl1 = bot.risk_flags("Honor", 5.0, 1)
check("H: склонение «при 1 отзыве»", "1 отзыве" in fl1[0], True)
check("H: _short с многоточием", bot._short("Кроссовки спортивные в сетку дышащие летние", 24).endswith("…"), True)

# --- G. relevance поиска ---
check("G: куртка ≠ кроссовки", bot._search_relevant("куртка зимняя мужская", "Высокие кроссовки для девочки"), False)
check("G: кроссовки ≡ кроссовки", bot._search_relevant("кроссовки мужские для бега", "Кроссовки спортивные в сетку"), True)

print("FAILS=%d" % fails)
sys.exit(1 if fails else 0)
