# -*- coding: utf-8 -*-
"""search_spec.py — явный фильтр конфликтов атрибутов для поисковых запросов.

25.12.2026: WB отдаёт 100 смешанных товаров, а bot._search_relevant сверял
только пересечение 4-буквенных корней — запрос «Оперативная память ddr5 64gb»
пропускал DDR4/16GB/32GB мусор. query_conflict отклоняет только ЯВНЫЕ
несоответствия (поколение DDR, объём, мощность, объём-литры, частота, вес,
диагональ, пол/возраст, 4K); отсутствующий/неизвестный атрибут никогда не
конфликтует. ЕДИНСТВЕННОЕ исключение — строгое правило явной ёмкости для
запросов памяти/накопителей: если в запросе есть явная ёмкость и контекст
памяти/накопителя (память, ОЗУ, RAM, DDR, DIMM, SSD, HDD, NVMe, флеш,
накопитель, microSD, жесткий диск, карта памяти), а в названии ёмкость
не указана — конфликт.
Чистый stdlib, без сети/БД.
"""
from __future__ import annotations

import re

__all__ = ["query_conflict"]

_NUM = r"\d+(?:[.,]\d+)?"


def _norm(s) -> str:
    return (s or "").lower().replace("ё", "е")


def _vals(run: str) -> list[float]:
    """Числа из строки-запуска («16 32 64») -> [16.0, 32.0, 64.0]."""
    out = []
    for m in re.findall(_NUM, run or ""):
        try:
            out.append(float(m.replace(",", ".")))
        except ValueError:
            pass
    return out


# --- DDR/тех-семейство: ddr5/ddr4, wifi6, pcie4, usb3 ... ---
_FAMILY_RE = re.compile(r"([a-z]{2,6})(\d{1,2})(?![0-9a-z])")


def _family(s: str) -> dict[str, set[int]]:
    fam: dict[str, set[int]] = {}
    for pref, num in _FAMILY_RE.findall(s):
        fam.setdefault(pref, set()).add(int(num))
    return fam


# --- объём (GB): тб×1000; гб×1; одиночные g/г только с память-контекстом ---
_MEM_CONTEXT_RE = re.compile(
    r"памят[ьи]|озу|ram|ddr|dimm|sodimm|ssd|hdd|nvme|флеш|накопит|microsd|"
    r"жестк\w*\s+диск|карта памяти|видеокарт")
# запуск чисел с общим хвостовым юнитом: «16 32 64 ГБ», «64GB», «1000 Gb».
# юнит допускает смешанные написания ([тt][бb]|[гg][бb]|[гg], re.I: «тб»,
# «tb», «тb», «ТB», «гб», «g»); (?<![a-zа-я]) — число не должно быть хвостом
# буквенного токена («ddr5» → фантомные 5 ГБ, «CL32» → 32): такие числа ловят
# кит-паттерны и семейство.
_CAP_RUN_RE = re.compile(
    rf"(?<![a-zа-я])({_NUM}(?:[\s,+/]?{_NUM})*)\s*([тt][бb]|[гg][бb]|[гg])",
    re.I)
# Волна 29 (fix 6a): склейка числа с накопителем БЕЗ юнита — «512ssd»,
# «512 SSD», «1tb ssd» («tb» ловит _CAP_RUN_RE, а «512ssd» — только здесь).
# Значение трактуем как ГБ: накопители пишутся в ГБ/ТБ-шкале, «512» в
# контексте ssd/hdd/nvme/emmc — объём, не дюймы/частота.
_CAP_GLUE_RE = re.compile(
    r"(?<![a-zа-я])(\d{2,4})\s*(ssd|hdd|nvme|emmc)(?![a-zа-я0-9])", re.I)
# кит-множители: «2x32GB», «2×32 ГБ», «2х16», «16gb*2», «8 гб x 4»
_KIT_A_RE = re.compile(
    rf"(\d{{1,3}})\s*[xх×✕*]\s*({_NUM})\s*([тt][бb]|[гg][бb]|[гg])?",
    re.I)
_KIT_B_RE = re.compile(
    rf"({_NUM})\s*([тt][бb]|[гg][бb]|[гg])\s*[*xх×✕]\s*(\d{{1,3}})",
    re.I)

# строгий контекст памяти/накопителя (БЕЗ «видеокарт»: видеокарты не требуют
# явной ёмкости в названии)
_STRICT_CAP_RE = re.compile(
    r"памят[ьи]|озу|(?<![a-z])ram(?![a-z])|ddr|dimm|sodimm|ssd|hdd|nvme|"
    r"флеш|накопит|microsd|жестк\w*\s+диск|карта памяти", re.I)
# RAM-контекст для суффикса модели (дефис или подчёркивание):
# «KF552C40BBAK4-64»/«KF552C40BBAK4_512» -> 64/512 ГБ
_RAM_CTX_RE = re.compile(
    r"памят[ьи]|озу|(?<![a-z])ram(?![a-z])|ddr|dimm|sodimm", re.I)
_RAMSUF_RE = re.compile(r"[-–—_]\s*(\d{1,3})(?![0-9a-zа-я])")
_RAMSUF_VALS = {4, 8, 12, 16, 24, 32, 48, 64, 96, 128, 256, 512}


def _unit_gb(unit: str | None) -> float | None:
    if not unit:
        return None
    u = unit.lower().replace("т", "t").replace("б", "b").replace("г", "g")
    if u == "tb":
        return 1000.0
    if u in ("gb", "g"):
        return 1.0
    return None


def _capacities(text: str, ctx_ok: bool) -> set[float]:
    """Множество объёмов в GB: запуски + кит-итог + значение на модуль."""
    vals: set[float] = set()
    for run, unit in _CAP_RUN_RE.findall(text):
        mult = _unit_gb(unit)
        if mult is None:
            continue
        for v in _vals(run):
            if unit.lower() in ("г", "g"):
                if not ctx_ok or v != int(v):
                    continue  # одиночный г/g — только память-контекст, целые
            vals.add(v * mult)
    # Волна 29 (fix 6a): «512ssd»/«512 SSD» — число со склейкой на накопитель.
    for num, _dev in _CAP_GLUE_RE.findall(text):
        vals.add(float(num))
    for a, b, unit in _KIT_A_RE.findall(text):
        mult = _unit_gb(unit)
        if unit and mult is None:
            continue
        if unit is None:
            # кит без юнита («2х16») — только память-контекст и правдоподобные
            # значения (иначе «Gen 4x4»/«4.0 x4» дают фейковые 16/0)
            if not ctx_ok or not (8.0 <= float(b.replace(",", ".")) <= 64.0):
                continue
            total = float(a) * float(b.replace(",", "."))
            if not (16.0 <= total <= 512.0):
                continue
            vals.add(total)
            vals.add(float(b.replace(",", ".")))
            continue
        if unit.lower() in ("г", "g") and not ctx_ok:
            continue
        va = float(a)
        vb = float(b.replace(",", "."))
        vals.add(va * vb)  # итог кита
        vals.add(vb)       # значение на модуль
    for v1, unit, v2 in _KIT_B_RE.findall(text):
        mult = _unit_gb(unit)
        if mult is None:
            continue
        if unit.lower() in ("г", "g") and not ctx_ok:
            continue
        va = float(v1.replace(",", "."))
        vb = float(v2)
        vals.add(va * vb)
        vals.add(va)
    # суффикс модели в RAM-контексте: «KF552C40BBAK4-64» -> 64 ГБ
    if _RAM_CTX_RE.search(text):
        for m in _RAMSUF_RE.finditer(text):
            v = int(m.group(1))
            if v in _RAMSUF_VALS:
                vals.add(float(v))
    return vals


def _set_conflict(q: set[float], t: set[float], tol: float) -> bool:
    """Конфликт, если оба множества непусты и ни одна пара не в tol."""
    if not q or not t:
        return False
    for a in q:
        for b in t:
            if abs(a - b) <= tol * max(a, b):
                return False
    return True


# --- накопительные ёмкости отдельно от ОЗУ (волна 29, fix 6a) ---
# «ноутбук 16gb 512ssd» против «16gb 1tb ssd»: ОЗУ совпадает и спасает
# общий _set_conflict, а накопитель 512≠1000 — конфликт. Ёмкость считается
# накопительной, если склеена со словом накопителя («512ssd») либо стоит
# РЯДОМ с ним («1tb ssd», «960gb nvme»): ОЗУ («16gb 512ssd» — после 16gb
# идёт число, а не слово накопителя) в множество не попадает.
_STORAGE_WORDS = r"(?:ssd|hdd|nvme|emmc|накопит\w*|флеш\w*|microsd)"
_STORAGE_UNIT = r"(?:[тt][бb]|[гg][бb]|[гg])"
_STORAGE_RUN_RE = re.compile(
    rf"(?<![a-zа-я])({_NUM})\s*({_STORAGE_UNIT})\s*{_STORAGE_WORDS}\b", re.I)
_STORAGE_PRE_RE = re.compile(
    rf"(?:{_STORAGE_WORDS})\b[^0-9]{{0,4}}({_NUM})\s*({_STORAGE_UNIT})?", re.I)


def _storage_caps(text: str) -> set[float]:
    """Ёмкости накопителей: склейки («512ssd») + запуски рядом со словом
    накопителя («1tb ssd», «ssd 960gb»). Единицы приводятся к ГБ."""
    vals: set[float] = set()
    for num, _dev in _CAP_GLUE_RE.findall(text):
        vals.add(float(num))
    for num, unit in _STORAGE_RUN_RE.findall(text):
        mult = _unit_gb(unit)
        if mult is not None:
            vals.add(float(num.replace(",", ".")) * mult)
    for num, unit in _STORAGE_PRE_RE.findall(text):
        mult = _unit_gb(unit) or 1.0  # «ssd 512» без юнита — ГБ
        vals.add(float(num.replace(",", ".")) * mult)
    return vals


def _storage_conflict(q: str, t: str, ctx_ok: bool) -> bool:
    """Конфликт накопителей: множества непусты с обеих сторон и ни одна
    пара не в 2.5% (960GB ≠ 1TB; 1024 vs 1000 — допуск реального ТБ)."""
    if not ctx_ok:
        return False
    sq, st = _storage_caps(q), _storage_caps(t)
    return _set_conflict(sq, st, 0.025)


# --- мощность / объём-литры / частота / вес ---
_POWER_RE = re.compile(rf"({_NUM})\s*(?:вт|w)(?![а-яa-z])", re.I)
_VOL_RE = re.compile(rf"({_NUM})\s*(мл|ml|литр\w*|л)(?![а-яa-z])", re.I)
_FREQ_RE = re.compile(
    rf"({_NUM})\s*(мгц|ггц|гц|mhz|ghz|hz|mt\s*/?\s*s)", re.I)
_WEIGHT_RE = re.compile(rf"({_NUM})\s*(кг|kg|г|g)(?!\w)", re.I)


def _nums(regex, text: str) -> set[float]:
    out: set[float] = set()
    for m in regex.finditer(text):
        try:
            out.add(float(m.group(1).replace(",", ".")))
        except ValueError:
            pass
    return out


def _vols(text: str) -> set[float]:
    """Объёмы в литрах: мл/ml ×0.001, л/литр* ×1."""
    out: set[float] = set()
    for m in _VOL_RE.finditer(text):
        try:
            v = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        if m.group(2).lower() in ("мл", "ml"):
            v *= 0.001
        out.add(v)
    return out


def _weights(text: str) -> set[float]:
    """Весы в граммах: кг/kg ×1000, г/g ×1."""
    out: set[float] = set()
    for m in _WEIGHT_RE.finditer(text):
        try:
            v = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        if m.group(2).lower() in ("кг", "kg"):
            v *= 1000.0
        out.add(v)
    return out


def _freqs(text: str) -> set[float]:
    """Частоты в МГц: ггц/ghz ×1000, остальное ×1."""
    out: set[float] = set()
    for m in _FREQ_RE.finditer(text):
        try:
            v = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        if m.group(2).lower().replace(" ", "") in ("ггц", "ghz"):
            v *= 1000.0
        out.add(v)
    return out


# --- диагональ ---
_QUERY_INCH_RE = re.compile(r"(\d{2,3})\s*(?:дюйм[а-я]*|[\"“”'])", re.I)
_TV_KW_RE = re.compile(r"телевизор|монитор|диагональ", re.I)
_TITLE_INCH_RE = re.compile(rf"(\d{{2,3}}(?:[.,]\d+)?)\s*(?:дюйм\w*|inch|[\"“”'])",
                            re.I)


def _diagonal_conflict(query: str, title: str) -> bool:
    m = _QUERY_INCH_RE.search(query)
    if m:
        n = float(m.group(1))
    elif _TV_KW_RE.search(query):
        nums = re.findall(r"\d{2,3}", query)
        n = None
        for x in nums:
            if 32 <= int(x) <= 85:
                n = float(x)
                break
        if n is None:
            return False
    else:
        return False
    exp = _TITLE_INCH_RE.findall(title)
    if exp:
        for e in exp:
            if abs(float(e.replace(",", ".")) - n) <= 0.5:
                return False
        return True
    return re.search(rf"(?<!\d){int(n)}(?!\d)", title) is None


# --- пол / возраст ---
_MALE_RE = re.compile(r"мужск|мужчин")
_FEMALE_RE = re.compile(r"женск|женщин")
_UNISEX_RE = re.compile(r"унисекс")
_CHILD_RE = re.compile(r"детск|подростк|малыш")
_ADULT_RE = re.compile(r"взросл")

# --- разрешение (4K) ---
_Q4K_RE = re.compile(r"4\s*k|uhd", re.I)
_T4K_RE = re.compile(r"4\s*k|uhd", re.I)
_T_LOWRES_RE = re.compile(r"fhd|full\s*hd|1080p|2\s*k|qhd|hd\s*ready|\bhd\b",
                          re.I)


def query_conflict(query: str, title: str) -> bool:
    """True только при явном несоответствии атрибутов запроса и названия.

    Непустые множества обоих сторон и ни одной близкой пары -> конфликт;
    отсутствующая информация не конфликтует (исключение — строгая ёмкость
    памяти/накопителей, см. модуль); исключения гасятся.
    """
    try:
        q = _norm(query)
        t = _norm(title)
        if not q or not t:
            return False

        # DDR/тех-семейство (ddr5 vs ddr4, wifi6 vs wifi5, pcie4 vs pcie3...)
        fq, ft = _family(q), _family(t)
        for pref in fq.keys() & ft.keys():
            if fq[pref] and ft[pref] and fq[pref].isdisjoint(ft[pref]):
                return True

        # nvme-запрос против sata-only названия
        if "nvme" in q and "sata" in t and "nvme" not in t:
            return True

        # 4K-запрос против только-старых разрешений
        if _Q4K_RE.search(q) and not _T4K_RE.search(t) \
                and _T_LOWRES_RE.search(t):
            return True

        # объём в GB (контекст памяти/накопителя — по запросу и названию вместе)
        ctx_ok = bool(_MEM_CONTEXT_RE.search(q + " " + t))
        q_caps = _capacities(q, ctx_ok)
        t_caps = _capacities(t, ctx_ok)
        if _set_conflict(q_caps, t_caps, 0.04):
            return True
        # Волна 29 (fix 6b): накопители — маркетинговые значения не
        # равноценны (960GB ≠ 1TB: реальный резерв ~890 ГБ против 1000).
        # Для пар «накопитель против накопителя» допуск сужаем 4% → 2.5%:
        # 1000 vs 960 = 4% → конфликт; 1024 vs 1000 (реальный объём ТБ,
        # 2.3%) и 512 vs 500 остаются допустимыми. Кноб: 0.025 здесь.
        _sto_q = any(w in q for w in ("ssd", "hdd", "nvme", "emmc", "накопит"))
        _sto_t = any(w in t for w in ("ssd", "hdd", "nvme", "emmc", "накопит"))
        if _sto_q and _sto_t and _set_conflict(q_caps, t_caps, 0.025):
            return True
        # Волна 29 (fix 6a): накопительные ёмкости отдельно от ОЗУ —
        # «ноутбук 16gb 512ssd» против «16gb 1tb ssd»: ОЗУ совпадает
        # (16≡16) и спасает общий _set_conflict, а накопитель 512≠1000 —
        # это конфликт. Сравниваем только ёмкости, связанные со словом
        # накопителя (см. _storage_caps).
        if _storage_conflict(q, t, ctx_ok):
            return True

        # строгое правило: запрос памяти/накопителя с явной ёмкостью,
        # а в названии ёмкость отсутствует -> конфликт
        if _STRICT_CAP_RE.search(q) and q_caps and not t_caps:
            return True

        # мощность (±1%)
        if _set_conflict(_nums(_POWER_RE, q), _nums(_POWER_RE, t), 0.01):
            return True

        # объём-литры (±1%, мл нормализуются к литрам)
        if _set_conflict(_vols(q), _vols(t), 0.01):
            return True

        # частота (ггц×1000, ±1%)
        if _set_conflict(_freqs(q), _freqs(t), 0.01):
            return True

        # вес (±1%, кг нормализуются к граммам)
        if _set_conflict(_weights(q), _weights(t), 0.01):
            return True

        # диагональ
        if _diagonal_conflict(q, t):
            return True

        # пол (унисекс не конфликтует)
        male_q, female_q = bool(_MALE_RE.search(q)), bool(_FEMALE_RE.search(q))
        male_t, female_t = bool(_MALE_RE.search(t)), bool(_FEMALE_RE.search(t))
        if female_t and not male_t and not _UNISEX_RE.search(t):
            if male_q:
                return True
        if male_t and not female_t and not _UNISEX_RE.search(t):
            if female_q:
                return True

        # возраст
        child_q, adult_q = bool(_CHILD_RE.search(q)), bool(_ADULT_RE.search(q))
        child_t, adult_t = bool(_CHILD_RE.search(t)), bool(_ADULT_RE.search(t))
        if child_q and adult_t:
            return True
        if adult_q and child_t:
            return True

        return False
    except Exception:  # noqa: BLE001 — фильтр никогда не ломает поиск
        return False
