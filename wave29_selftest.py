# -*- coding: utf-8 -*-
"""Wave 29 (26.12.2026): классы ошибок мэтчинга из analysis_20261226/01-accuracy.md.

Детерминированный прогон без сети/LLM. Фиксы:
  1. вариант-модификаторы: «+»/«ti»/«fe»/«super» — асимметрия = ДРУГАЯ модель
     (cross.py _VARIANT_MODS, _PLUS_MARK_RE, model_tokens tail-glue);
  2. точное совпадение модели не коротит trim-уровень комплектации
     («Dyson V15» ≠ «Dyson V15 Detect Absolute», _tail_extension);
  3. региональные суффиксы длинных кодов ТВ («55OLED85LA» ≡ «55OLED85»,
     _model_cores(tv=True) + _TV_REGION_RE);
  4. бренд-гейт: кандидат без бренда (Ozon/Avito/YM, cand_brand="") и без
     модельных токенов — решение по значимым словам и числам («Dell XPS
     13 9310» ≡ «XPS 13 9310 ноутбук 13.3»);
  5. транслит-алиасы RU→LAT (_TRANSLIT_ALIASES): «Галакси S24 Ультра» ≡
     «Galaxy S24 Ultra» (brand_tokens/model_tokens/_syn_normalize);
  6. search_spec: склейки ёмкости («512ssd») и допуск накопителей
     (960GB ≠ 1TB: tol 4%→2% + _storage_conflict отдельно от ОЗУ);
  7. словарь аксессуаров без «для» («Пленка Hydrogel iPhone 15» — аксессуар,
     «пылесос с плёнкой» — не отказ), cross._extra_accessory_hit.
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


# ---------------- 1. вариант-модификаторы ----------------

def case_variant_mods():
    print("== 1. вариант-модификаторы (+/ti/fe/super) ==")
    check("S24 ≠ S24+ («+» — вариант)",
          sim("Samsung Galaxy S24", "Samsung Galaxy S24+") is False)
    check("S24 ≠ S24 Plus (словесный плюс, регрессия)",
          sim("Samsung Galaxy S24", "Samsung Galaxy S24 Plus") is False)
    check("RTX 4070 ≠ 4070 Ti",
          sim("NVIDIA GeForce RTX 4070", "RTX 4070 Ti") is False)
    check("Tab S9 ≠ S9 FE (FE объявлен вариантом)",
          sim("Samsung Galaxy Tab S9", "Samsung Galaxy Tab S9 FE") is False)
    check("S24 Ultra ≡ S24 Ultra (идентичность)",
          sim("Samsung Galaxy S24 Ultra", "Samsung Galaxy S24 Ultra") is True)
    check("S40 ≠ S40 Ultra (регрессия wave6C)",
          cross._modifier_conflict("Пылесос Roborock S40",
                                   "Пылесос Roborock S40 Ultra") is True)
    check("Ultra HD/HDR10+ — не конфликт (регрессия wave6C)",
          cross._modifier_conflict(
              'Телевизор 55" 55P7L QLED 4 K Ultra HD Smart TV',
              "TCL Телевизор 55P7L QLED HDR10+ Dolby Vision 55″ 4K UHD")
          is False)
    check("«128GB + Смарт часы» — разделитель комплекта, не плюс-вариант",
          cross._modifier_conflict(
              "Смартфон Galaxy A15 4 128GB + Смарт часы",
              "Samsung Смартфон Galaxy A15 4G, поддержка NFC 4/128 ГБ")
          is False)


# ---------------- 2. trim-уровень до точного совпадения ----------------

def case_trim_levels():
    print("== 2. trim-уровень комплектации ==")
    check("Dyson V15 ≠ V15 Detect Absolute",
          sim("Dyson V15", "Dyson V15 Detect Absolute") is False)
    check("V15 Detect Absolute ≡ V15 Detect Absolute (идентичность)",
          sim("Dyson V15 Detect Absolute",
              "Dyson V15 Detect Absolute") is True)
    check("Dell XPS 13 9310 ≡ XPS 13 9310 (без модельных токенов — не резать)",
          sim("Dell XPS 13 9310", "XPS 13 9310 ноутбук 13.3") is True)


# ---------------- 3. региональные суффиксы ТВ ----------------

def case_tv_suffixes():
    print("== 3. региональные суффиксы кодов ТВ ==")
    check("LG 55OLED85 ≡ LG 55OLED85LA",
          sim("Телевизор LG 55OLED85", "LG 55OLED85LA") is True)
    check("LG 55OLED85 ≡ LG 55OLED85 (идентичность)",
          sim("Телевизор LG 55OLED85", "LG 55OLED85") is True)
    check("короткий код не режется: TV S ≠ TV X (регрессия wave6C)",
          sim("Телевизор TV X Mini LED 55 2026",
              "Xiaomi Телевизор TV S Mini LED 55 2026 55″ 4K UHD") is False)
    check("цветовой суффикс куртки — регрессия 1ж (_code_conflict)",
          cross._code_conflict("The North Face NF0A5GJF-KX7",
                               "The North Face NF0A5GJF-BRI") is True)


# ---------------- 4. бренд-гейт: кандидат без бренда ----------------

def case_brandless_candidate():
    print("== 4. бренд-гейт при пустом бренде кандидата ==")
    check("Dell XPS 13 9310 ≡ XPS 13 9310 ноутбук 13.3 (cand_brand='')",
          sim("Dell XPS 13 9310", "XPS 13 9310 ноутбук 13.3") is True)
    check("чужая модель при пустом бренде — отказ",
          sim("Dell XPS 13 9310", "Lenovo IdeaPad 5 14IGL06 ноутбук") is False)
    check("бренд источника есть у кандидата — гейт прежний (регрессия)",
          sim("Samsung Galaxy A15 4 128GB",
              "Samsung Смартфон Galaxy A15 4/128 ГБ") is True)


# ---------------- 5. транслит-алиасы ----------------

def case_translit():
    print("== 5. транслит-алиасы RU→LAT ==")
    check("Галакси S24 Ультра ≡ Galaxy S24 Ultra",
          sim("Samsung Galaxy S24 Ultra 256GB",
              "Смартфон Samsung Галакси S24 Ультра 256 ГБ") is True)
    check("brand_tokens: «Галакси» → galaxy",
          "galaxy" in cross.brand_tokens("Галакси S24"))
    check("model_tokens: транслит даёт те же токены",
          bool(cross.model_tokens("Галакси S24 Ультра")
               & cross.model_tokens("Galaxy S24 Ultra")))
    check("_syn_normalize: «ультра» → ultra (регрессия _TERM_CANON)",
          cross._syn_normalize("Ультра") == "ultra")


# ---------------- 6. search_spec: склейки и допуск накопителей ----------------

def case_storage():
    print("== 6. ёмкость: склейки и допуск накопителей ==")
    check("512ssd vs 1TB SSD — конфликт (склейка числа)",
          search_spec.query_conflict("ноутбук 16gb 512ssd",
                                     "Ноутбук 16GB 1TB SSD") is True)
    check("960GB не удовлетворяет запросу 1TB (tol 2%)",
          search_spec.query_conflict("ssd 1tb nvme", "SSD 960GB NVMe") is True)
    check("1tb ≡ 1000 Gb (регрессия wave26)",
          search_spec.query_conflict("ssd 1tb nvme",
                                     "Kingston SSD 1000 Gb NVMe") is False)
    check("1024 vs 1000 — допуск (реальный объём ТБ)",
          search_spec.query_conflict("ssd 1tb nvme", "SSD 1024GB NVMe") is False)
    check("1000 г ≡ 1 кг (регрессия wave26 — вес не тронут)",
          search_spec.query_conflict("мешок 1000 г", "Мешок 1 кг") is False)
    check("ОЗУ 16gb ≡ 16gb при разных накопителях — конфликт по накопителю",
          search_spec.query_conflict("ноутбук 16gb 512ssd",
                                     "Ноутбук 16GB 1TB SSD") is True)


# ---------------- 7. аксессуарный словарь без «для» ----------------

def case_accessory_vocab():
    print("== 7. аксессуары без предлога «для» ==")
    check("Пленка Hydrogel iPhone 15 — аксессуар",
          cross.is_accessory("Пленка Hydrogel iPhone 15") is True)
    check("Пленка Hydrogel Galaxy A54 — аксессуар",
          cross.is_accessory("Пленка Hydrogel Galaxy A54") is True)
    check("Пылесос Samsung с плёнкой — НЕ аксессуар (комплект)",
          cross.is_accessory("Пылесос Samsung с плёнкой") is False)
    check("Камера с плёнкой в комплекте — НЕ аксессуар",
          cross.is_accessory("Камера Samsung с плёнкой в комплекте") is False)
    check("Смартфон Galaxy S24 — НЕ аксессуар (регрессия)",
          cross.is_accessory("Смартфон Samsung Galaxy S24") is False)
    check("is_source_accessory: плёнка-голова — отказ",
          cross.is_source_accessory("Пленка Hydrogel iPhone 15") is True)


def main():
    case_variant_mods()
    case_trim_levels()
    case_tv_suffixes()
    case_brandless_candidate()
    case_translit()
    case_storage()
    case_accessory_vocab()
    print()
    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    for f in FAILS:
        print("  FAILED: " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
