# -*- coding: utf-8 -*-
"""Wave 38 (26.12.2026): ложные accept'ы мэтчинга из golden-набора (333).

Цель волны: similar-FP 20 → ≤8, similar-F0.5 0.8531 → ≥0.90, recall ≥0.84.
Детерминированный прогон без сети/LLM. Фиксы:
  1. вариант-модификаторы без модельных токенов (g004): «rtx4070» — tech-токен,
     mt/cmt пусты; асимметрия модификатора (Ti) — единственный различитель,
     гейт 4b применяется и при пустых mt/cmt;
  2. пара «ОЗУ/накопитель» (g173/g177/g190/g192/g194): «8/128» ≠ «8/256» —
     RAM совпадает и спасает _mem_compatible, накопитель — другой SKU;
     контекст устройства: смартфон/ноутбук/планшет/_LAPTOP_LINES
     («Dell XPS 13 9310» — слово-устройства нет);
  3. диагональ (g026): 55 vs 50 при явных числах — конфликт через
     search_spec.query_conflict (гейт 1д3 в _similar, без дублирования);
  4. аксессуар-голова (g031) и чехол для наушников (g287): «Пленка …»,
     «Чехол для AirPods …» — аксессуар; airpod/айрподс добавлены в
     _DEVICE_NOUN_RE (strategies.py);
  5. геймпад/джойстик (g281): периферия консоли — soft-ядро (_SOFT_STANDALONE_CORES),
     аксессуаром становится только с явной связью «для устройства»;
  6. брендовый escape по границе слова: «15» не ищется внутри «150»
     (_num_boundary_in);
  7. транслит-алиасы в мягком гейте (g132–g150): _soft_similar прогоняет обе
     стороны через _syn_normalize; канон транслита в brand_tokens проходит
     через алиасы и стоп-наборы («Эйрпотс»→«apple», «бокс»→«xbox»,
     «макс» — модификатор, не бренд);
  8. региональный суффикс кода ТВ без слова «телевизор» (g152):
     «48OLED83» ≡ «48OLED83LA» — гейт 4г после 4в, срез ТОЛЬКО региона
     (_TV_REGION_RE), ведущие цифры не трогаем (wave9: «82XM0116IN» ≠ «XM0116IN»);
  9. бренд-хвост при len(sig)==2 (g165): «Dell XPS 13 Plus 9320» ≡
     «XPS 13 Plus 9320 ноутбук 13.4» — кандидат вправе не повторять бренд-голову;
 10. сетевое поколение (g248): «A15 5G» ≠ «A15 4G» при указании у обеих
     сторон; однобокое 5G не конфликтует (потеря площадки).
"""
import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import cross  # noqa: E402
import search_spec  # noqa: E402
import strategies  # noqa: E402

CHECKS = 0
FAILS = []


def check(name, ok, detail=""):
    global CHECKS
    CHECKS += 1
    if ok:
        print("OK   " + name)
    else:
        FAILS.append(name)
        print("FAIL " + name + (" :: " + str(detail) if detail else ""))


def sim(title, cand):
    return cross._similar(title, cand, "", "")


# ---------------- 1. вариант-модификаторы без mt/cmt (g004) ----------------

def case_variant_no_tokens():
    print("== 1. вариант-модификаторы при пустых mt/cmt (g004) ==")
    check("RTX 4070 ≠ RTX 4070 Ti (tech-фильтр, модификатор — различитель)",
          sim("NVIDIA GeForce RTX 4070", "NVIDIA GeForce RTX 4070 Ti") is False)
    check("RTX 4070 ≡ RTX 4070 (регрессия: та же карта)",
          sim("NVIDIA GeForce RTX 4070", "NVIDIA GeForce RTX 4070") is True)
    check("модификатор симметричен (Ti ≠ 4070 Ti, обратный порядок)",
          sim("NVIDIA GeForce RTX 4070 Ti", "NVIDIA GeForce RTX 4070") is False)


# ---------------- 2. пара «ОЗУ/накопитель» (g173/g177/g190/g192/g194) ----------------

def case_storage_pair():
    print("== 2. накопитель из пары ОЗУ/накопитель ==")
    check("Galaxy A55 8/128 ≠ 8/256 (g173)",
          sim("Samsung Galaxy A55 8/128", "Samsung Galaxy A55 8/256") is False)
    check("Redmi Note 13 Pro 8/128 ≠ 8/256 (g177)",
          sim("Xiaomi Redmi Note 13 Pro 8/128",
              "Xiaomi Redmi Note 13 Pro 8/256") is False)
    check("Dell XPS 13 9310 16/512 ≠ 16/1024, без слова-устройства (g190)",
          sim("Dell XPS 13 9310 16/512", "Dell XPS 13 9310 16/1024") is False)
    check("Honor MagicBook X16 16/512 ≠ 16/1024 (g192)",
          sim("Honor MagicBook X16 2024 16/512",
              "Honor MagicBook X16 2024 16/1024") is False)
    check("Vivobook 16/512 ≠ 16/1024 (g194)",
          sim("Ноутбук ASUS Vivobook 16/512",
              "Ноутбук ASUS Vivobook 16/1024") is False)
    check("та же пара — тот же SKU (регрессия)",
          sim("Samsung Galaxy A55 8/128", "Samsung Galaxy A55 8/128") is True)
    check("RAM-конфликт при равном накопителе (регрессия волны 7)",
          sim("Samsung Galaxy A55 8/128", "Samsung Galaxy A55 12/128") is False)
    check("_storage_pair_conflict: 16/512 vs 16/1024 — True",
          cross._storage_pair_conflict("Dell XPS 13 9310 16/512",
                                       "Dell XPS 13 9310 16/1024") is True)
    check("_storage_pair_conflict: 8/128 vs 8/256 — True",
          cross._storage_pair_conflict("Galaxy A55 8/128",
                                       "Galaxy A55 8/256") is True)


# ---------------- 3. диагональ (g026) ----------------

def case_diagonal():
    print("== 3. диагональ ТВ (g026) ==")
    check("телевизор 55 4k ≠ 50 4k",
          sim("телевизор 55 4k", "Телевизор 50 4K") is False)
    check("телевизор 55 4k ≡ 55 4K (регрессия)",
          sim("телевизор 55 4k", "Телевизор 55 4K") is True)
    check("query_conflict ловит 55 vs 50 (гейт 1д3 зовёт search_spec)",
          search_spec.query_conflict("телевизор 55 4k", "Телевизор 50 4K") is True)


# ---------------- 4. аксессуар-голова и чехол (g031, g287) ----------------

def case_accessory_heads():
    print("== 4. аксессуар-голова, чехол для AirPods ==")
    check("Galaxy A54 ≠ Пленка Hydrogel Galaxy A54 (g031)",
          sim("Samsung Galaxy A54", "Пленка Hydrogel Galaxy A54") is False)
    check("AirPods Pro 2 ≠ Чехол для AirPods Pro 2 (g287)",
          sim("Apple AirPods Pro 2", "Чехол для AirPods Pro 2") is False)
    check("airpod в _DEVICE_NOUN_RE (strategies)",
          bool(strategies._DEVICE_NOUN_RE.search("airpods")) is True)
    check("чехол для AirPods — аксессуар (is_accessory)",
          strategies.is_accessory("Чехол для AirPods Pro 2") is True)


# ---------------- 5. геймпад/джойстик (g281) ----------------

def case_gamepad():
    print("== 5. геймпад — периферия консоли (g281) ==")
    check("PS5 ≠ Джойстик DualSense для PlayStation 5 (g281)",
          sim("PlayStation 5", "Джойстик DualSense для PlayStation 5") is False)
    check("джойстик в _GLOBAL_ACCESSORY + soft-ядрах",
          "джойстик" in strategies._GLOBAL_ACCESSORY
          and "джойстик" in strategies._SOFT_STANDALONE_CORES)
    check("голый «Джойстик DualSense» — товар (soft-ядро, регрессия)",
          strategies.is_accessory("Джойстик DualSense") is False)


# ---------------- 6. брендовый escape по границе слова ----------------

def case_num_boundary():
    print("== 6. брендовый escape: число как целое слово ==")
    check("_num_boundary_in('15','a150') — False (подстрока)",
          cross._num_boundary_in("15", "a150 b") is False)
    check("_num_boundary_in('15','a15') — True (целое слово)",
          cross._num_boundary_in("15", "a15 b") is True)
    check("_num_boundary_in('15','150мл') — False",
          cross._num_boundary_in("15", "150мл") is False)
    check("escape: «iPhone 15» ≠ «iPhone 150 Pro» (число не подстрокой)",
          sim("Apple iPhone 15", "Apple iPhone 150 Pro") is False)


# ---------------- 7. транслит в мягком гейте и brand_tokens ----------------

def case_translit():
    print("== 7. транслит-алиасы (g132–g150) ==")
    check("AirPods Pro 2 ≡ Эйрпотс Про 2 (g132)",
          sim("Apple AirPods Pro 2", "Эйрпотс Про 2") is True)
    check("AirPods Max ≡ Эйрпотс Макс (g150)",
          sim("Apple AirPods Max", "Эйрпотс Макс") is True)
    check("PlayStation 5 ≡ Плейстейшн 5 (g139)",
          sim("PlayStation 5", "Плейстейшн 5") is True)
    check("Xbox Series X ≡ Икс-Бокс Series X (g146)",
          sim("Xbox Series X", "Икс-Бокс Series X") is True)
    check("brand_tokens('Эйрпотс Макс') = {apple} (канон через алиасы)",
          cross.brand_tokens("Эйрпотс Макс") == {"apple"})
    check("brand_tokens('Икс-Бокс') не содержит x/box как бренды (g146)",
          "x" not in cross.brand_tokens("Икс-Бокс Series X")
          or "box" not in cross.brand_tokens("Икс-Бокс Series X"))


# ---------------- 8. региональный суффикс кода ТВ (g152) ----------------

def case_tv_region():
    print("== 8. региональный суффикс кода ТВ (g152) ==")
    check("LG 48OLED83 ≡ LG 48OLED83LA (g152)",
          sim("LG 48OLED83", "LG 48OLED83LA") is True)
    check("wave9: 82XM0116IN ≠ XM0116IN (ведущие цифры не режем)",
          sim("Ноутбук ASUS 82XM0116IN", "ASUS Ноутбук XM0116IN") is False)
    check("wave9: Телевизор 55QNED82A6B ≡ 55 QNED82A6B (диагональ в коде, регрессия)",
          sim("Телевизор LG 55QNED82A6B", "LG Телевизор 55 QNED82A6B") is True)


# ---------------- 9. бренд-хвост при len(sig)==2 (g165) ----------------

def case_brandless_xps():
    print("== 9. бренд-хвост при двух значимых словах (g165) ==")
    check("Dell XPS 13 Plus 9320 ≡ XPS 13 Plus 9320 ноутбук 13.4 (g165)",
          sim("Dell XPS 13 Plus 9320", "XPS 13 Plus 9320 ноутбук 13.4") is True)
    check("wave29: Dell XPS 13 9310 ≡ XPS 13 9310 ноутбук 13.3 (регрессия)",
          sim("Dell XPS 13 9310", "XPS 13 9310 ноутбук 13.3") is True)


# ---------------- 10. сетевое поколение (g248) ----------------

def case_net_gen():
    print("== 10. сетевое поколение 4G/5G (g248) ==")
    check("A15 5G ≠ A15 4G (у обеих сторон)",
          sim("Samsung Galaxy A15 5G", "Samsung Galaxy A15 4G") is False)
    check("однобокое 5G не конфликтует (кандидат без 5G — потеря площадки)",
          sim("Samsung Galaxy A15 5G", "Samsung Galaxy A15") is True)
    check("_net_gen_conflict: {5} vs {4} — True",
          cross._net_gen_conflict("Galaxy A15 5G", "Galaxy A15 4G") is True)
    check("_net_gen_conflict: {5} vs {} — False",
          cross._net_gen_conflict("Galaxy A15 5G", "Galaxy A15") is False)


def main():
    case_variant_no_tokens()
    case_storage_pair()
    case_diagonal()
    case_accessory_heads()
    case_gamepad()
    case_num_boundary()
    case_translit()
    case_tv_region()
    case_brandless_xps()
    case_net_gen()
    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    if FAILS:
        for f in FAILS:
            print("  FAIL: " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())