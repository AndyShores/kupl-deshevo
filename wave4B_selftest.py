# -*- coding: utf-8 -*-
"""wave4B_selftest — покатегорийный strict-мэтчинг cross._similar.

Проверяет границы same/different по 6 категориям + аксессуары/реплики/
состояние/поколение-индекс ASUS. Выход: SOLID-таблица пройдено/упало,
trace пишется в wave4B_selftest_trace.txt (UTF-8, без BOM, через Python).
"""
import io
import sys

sys.path.insert(0, r"C:\Users\Andy\AppData\Local\Temp\opencode\kupl-dev")
import cross  # noqa: E402

# (категория, тайтл источника, тайтл кандидата, ожидание same/different)
CASES = [
    # --- smartfony ---
    ("smartfony", "Samsung Galaxy S24 Ultra 12 256 ГБ",
     "Samsung Galaxy S24 Ultra 256 ГБ", True),
    ("smartfony", "Samsung Galaxy S24 Ultra 12 256 ГБ",
     "Samsung Galaxy S26 Ultra 12 256 ГБ", False),          # поколение
    ("smartfony", "iPhone 15 Pro Max 256 ГБ, новый",
     "Восстановленный Apple iPhone 15 Pro Max 256 ГБ", False),  # состояние
    ("smartfony", "iPhone 15 Pro Max 1 ТБ",
     "iPhone 15 Pro Max 256 ГБ", False),                    # объём памяти
    # --- noutbuki ---
    ("noutbuki", "Ноутбук Vivobook 15 X1504MA-BQ645",
     "ASUS X1504MA-BQ645 Ноутбук 15.6\"", True),
    ("noutbuki", "Ноутбук Vivobook 15 X1504VA",
     "ASUS F1504VA-BQ336 Ноутбук", False),                  # индекс модели
    # --- tv ---
    ("tv", "Телевизор 55\" MiniLED UE55M1EHAUXPY",
     "Samsung Телевизор UE55M1EHAUXPY 55\" 4K UHD", True),
    ("tv", "Телевизор 55\" 4K UE55M1EHAUXPY",
     "Телевизор 65\" UE55M1EHAUXPY", False),               # диагональ
    # --- naushniki ---
    ("naushniki", "Беспроводные наушники Airpods Pro 2",
     "Наушники Apple AirPods Pro 2 (MTJV3)", True),
    ("naushniki", "Наушники Sony WH-1000XM5",
     "Наушники реплика Sony WH-1000XM5", False),           # реплика
    # --- pylesosy ---
    ("pylesosy", "Пылесос вертикальный VS20B75ADR5 EV",
     "Пылесос Samsung Jet 75B pro VS20B75ADR5", True),
    ("pylesosy", "Робот-пылесос Robot Vacuum S40",
     "Робот-пылесос Robot Vacuum S40 Pro", False),         # вариант Pro
    # --- krossovki ---
    ("krossovki", "Кроссовки air force 1 кеды белые",
     "Кроссовки Air Force 1 white", True),
    ("krossovki", "Кроссовки air force 1 кеды белые",
     "Кроссовки Air Force 1 Black", False),                # цвет (colorway)
    ("krossovki", "Кроссовки air force 1 кеды", "Кроссовки AF1", True),
    # --- аксессуары ---
    ("acc", "iPhone 15 Pro Max 256 ГБ", "Чехол для iPhone 15 Pro Max", False),
    ("acc", "Наушники Sony WH-1000XM5", "Амбушюры для Sony WH-1000XM5", False),
    ("acc", "Пылесос Dyson V11", "Фильтр для Dyson V11", False),
    # --- реплики / подделки ---
    ("replica", "Samsung Galaxy S24 Ultra", "Galaxy S24 Ultra реплика", False),
    ("replica", "Наушники AirPods Pro 2", "Наушники AiPods TWS", False),
    ("replica", "Наушники Apple AirPods Pro 2", "Наушники айрподс копия", False),
    # --- состояние ---
    ("cond", "iPhone 15 Pro Max, новый", "iPhone 15 Pro Max, б/у", False),
    ("cond", "Ноутбук Vivobook 15 X1504MA",
     "Ноутбук Vivobook 15 X1504MA, восстановленный", False),
    ("cond", "Samsung Galaxy S24 Ultra", "Samsung Galaxy S24 Ultra, витринный", False),
    # --- поколение / индекс модели ASUS ---
    ("gen", "ASUS Vivobook 15 X1504MA", "ASUS Vivobook 15 X1504VA", False),
    ("gen", "ASUS Vivobook 15 X1504MA", "ASUS Vivobook 15 X1508JA", False),
    ("gen", "ASUS Zenbook 14 UX3405", "ASUS Zenbook 14 UM3406", False),
]

lines = ["# wave4B selftest trace — cross._similar покатегорийный", ""]
passed = failed = 0
for cat, src, cand, expect in CASES:
    got = cross._similar(src, cand, "")
    ok = (got is expect)
    passed += ok
    failed += (not ok)
    mark = "OK " if ok else "FAIL"
    lines.append(f"{mark} [{cat:9}] same={expect!s:5} got={got!s:5}  {src!r}  <=>  {cand!r}")

lines.append("")
lines.append(f"Итого: passed={passed} failed={failed} из {len(CASES)}")
text = "\n".join(lines) + "\n"
with io.open(r"C:\Users\Andy\AppData\Local\Temp\opencode\kupl-dev\wave4B_selftest_trace.txt",
             "w", encoding="utf-8", newline="") as f:
    f.write(text)
print(text)
sys.exit(1 if failed else 0)