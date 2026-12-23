# -*- coding: utf-8 -*-
"""Семантический слой (17.12.2026): структурированная карточка товара от LLM,
память решений «тот же товар/другой» и история цен по товару.

Зачем: детерминированные эвристики (strategies.is_accessory, регулярки модели)
хрупки на новых категориях. Здесь LLM один раз извлекает поля товара
(kind: product/accessory/replica, тип, бренд, модель, характеристики с
единицами) в строгий JSON, результат кэшируется в БД (sem_cards) и
переиспользуется. Сравнение пар идёт по извлечённым полям (взвешенная оценка),
спорные случаи уходят в прежний verdict.match_check, а итог запоминается в
sem_labels (нарастающая память; ручные метки src='human' не протухают).
При недоступности/таймауте LLM все функции возвращают None — вызывающий код
падает на прежние детерминированные правила.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time

import config
import cross
import store
import verdict

log = logging.getLogger("semantic")

_CARD_SYSTEM_RULES = (
    "Ты — нормализатор карточек товаров маркетплейсов. Для каждого названия "
    "верни объект строго по схеме. Ответ — ТОЛЬКО JSON-массив без пояснений, "
    "без markdown и без текста вокруг.\n"
    "Схема элемента: {\"k\":\"p|a|r\",\"t\":\"тип товара\",\"b\":\"бренд\","
    "\"m\":\"модель\",\"d\":\"устройство для аксессуара\",\"s\":{\"ключ\":"
    "\"значение с единицей\"},\"c\":0.0..1.0}\n"
    "k: p — самостоятельный товар (клавиатура, компьютерная мышь, USB-кабель/"
    "провод, микрофон (в т.ч. USB/настольный/на подставке/для компьютера), "
    "веб-камера, объектив/фотообъектив (в т.ч. для камеры или смартфона, "
    "с байонетом Sony E/Canon EF), вентилятор, вентиляционная решётка "
    "(в т.ч. с вентилятором), "
    "щётки стеклоочистителя (автомобильные дворники), дрель, шуруповерт, "
    "коврик для йоги, повербанк/внешний "
    "аккумулятор, зарядная станция, книга, кастрюля, игрушка, инструмент, "
    "бытовая техника, одежда, косметика, рюкзак/сумка (в т.ч. для ноутбука), "
    "портфель, полноценные сумки (не чехол/футляр/сумка-конверт), "
    "фитнес-браслет, "
    "украшения и браслеты, штатив, "
    "селфи-палка/монопод, патрон/адаптер "
    "с датчиком движения (в т.ч. для лампочки), карта памяти, комплект сменных "
    "фильтров, автозапчасти и расходники как товар категории: воздушный/"
    "салонный фильтр, тормозные колодки, тормозные диски, свечи зажигания, "
    "коврики в салон, оплётка/чехол на руль, багажник на крышу, велокрепление, "
    "аккумулятор автомобильный); "
    "a — аксессуар или деталь ДЛЯ другого устройства (чехол, стекло, плёнка "
    "для телефона, планшета, ноутбука или часов; "
    "чехол/кейс/футляр/сумка-конверт/конверт/накладка для ноутбука — тоже a; "
    "тонер, светофильтр, венчик, кассеты, фотосумка/фоточехол — тоже a; "
    "зарядное устройство/адаптер/беспроводная зарядка, держатель, "
    "в т.ч. автомобильный держатель для телефона, коврик для мыши, "
    "фильтр/насадка/щётка/крышка для пылесоса, вентилятор охлаждения "
    "процессора; транспортная упаковка/чехол для мешка — тоже a; "
    "сумка/чехол для фотоаппарата и оптики — тоже a; "
    "ремешок/браслет для часов (в т.ч. «совместимый с Apple Watch» / "
    "«для Huawei Watch») — тоже a; "
    "ремешок/браслет для фитнес-браслета — тоже a); "
    "патрон/адаптер с датчиком движения для лампочки — это самостоятельный "
    "товар p, а не a; ремешок/браслет для часов — аксессуар a "
    "(отказ «не сам товар»).\n"
    "Микрофон, веб-камера, фотообъектив, USB-кабель — самостоятельные товары p. "
    "Сумка/чехол для фотоаппарата — аксессуар a. "
    "Граница сумки и чехла: сумка/рюкзак/портфель — товар p (даже для ноутбука); "
    "чехол/кейс/футляр/сумка-конверт/конверт/накладка — аксессуар a.\n"
    "r — реплика/копия бренда (есть слова «реплика», «копия», «по мотивам»).\n"
    "d заполняй только для k=a: для какого устройства аксессуар, иначе пусто.\n"
    "t — общее название вида товара в именительном падеже, 1–2 слова "
    "(«клавиатура», «пылесос», «платье»), без цвета и бренда.\n"
    "b — бренд из названия или пусто; m — только код/номер модели без "
    "памяти, размера и цвета (например P4, а не P4 6; K380; X300 FE) или пусто.\n"
    "s — до 4 ключевых характеристик, ключи: ram, storage, size, diag, power, "
    "weight, volume, qty; значения с единицами («16 ГБ», «256 ГБ», «55 дюйм»).\n"
    "c — твоя уверенность в k от 0 до 1."
)

_KIND_MAP = {
    "p": "product", "product": "product", "товар": "product",
    "a": "accessory", "accessory": "accessory", "аксессуар": "accessory",
    "part": "accessory", "деталь": "accessory", "комплектующая": "accessory",
    "r": "replica", "replica": "replica", "реплика": "replica",
    "копия": "replica",
}

_TYPE_STOP = {
    "для", "и", "с", "со", "на", "в", "во", "из", "от", "до", "по", "под",
    "над", "без", "а", "или", "набор", "комплект", "шт", "штук", "новый",
    "новая", "новое", "цвет", "цвета",
}

_ATTR_CANON = {
    "ram": "ram", "озу": "ram", "память": "ram", "оперативная": "ram",
    "storage": "storage", "накопитель": "storage", "rom": "storage",
    "diag": "diag", "диагональ": "diag", "экран": "diag",
    "size": "size", "размер": "size", "размеры": "size", "габариты": "size",
    "power": "power", "мощность": "power",
    "weight": "weight", "вес": "weight", "масса": "weight",
    "volume": "volume", "объем": "volume", "объём": "volume",
    "qty": "qty", "количество": "qty",
}
_CRITICAL_ATTRS = {"ram", "storage", "diag", "size", "power", "weight",
                   "volume", "qty"}

_UNIT_CANON = [
    (r"гигабайт[а-я]*", "gb"), (r"гб", "gb"), (r"gb", "gb"),
    (r"терабайт[а-я]*", "tb"), (r"тб", "tb"), (r"tb", "tb"),
    (r"мегабайт[а-я]*", "mb"), (r"мб", "mb"), (r"mb", "mb"),
    (r"миллилитр[а-я]*", "ml"), (r"мл", "ml"), (r"ml", "ml"),
    (r"ватт[а-я]*", "w"), (r"вт", "w"), (r"(?<=\d)w\b", "w"),
    (r"миллиметр[а-я]*", "mm"), (r"мм", "mm"), (r"mm", "mm"),
    (r"сантиметр[а-я]*", "cm"), (r"см", "cm"), (r"cm", "cm"),
    (r"дюйм[а-я]*", "in"), (r"inch(?:es)?", "in"), (r"дюйм", "in"),
    (r"литр[а-я]*", "l"), (r"(?<=\d)л\b", "l"), (r"(?<=\d)l\b", "l"),
    (r"кг", "kg"), (r"килограмм[а-я]*", "kg"), (r"(?<=\d)kg\b", "kg"),
    (r"г\b", "g"), (r"грамм[а-я]*", "g"),
]

_MODEL_JUNK = {"", "-", "нет", "модель", "модели", "none", "unknown", "n/a",
               "без модели"}

# --- P1/P2 (22.12.2026): A/B-вариант промпта, допуски атрибутов, калибровка ---
# Вариант B — более строгие правила различения «товар vs аксессуар» и
# комплектности (выбор владельца по метрикам фидбека).
_CARD_SYSTEM_RULES_B = (
    "\n\nДОПОЛНИТЕЛЬНО (вариант правил B): внимательно проверяй комплектность и "
    "количество (qty): набор из 2 шт — это НЕ то же самое, что 1 шт; "
    "аксессуар/деталь для устройства всегда k=a, даже если в названии есть "
    "слово «для»; реплика/копия бренда — всегда k=r. Указывай в s все "
    "числовые характеристики с единицами."
)

# Веса критичных атрибутов (совпало/конфликт) и допуски сравнения чисел.
_ATTR_WEIGHTS = {
    "ram": (1, -4), "storage": (1, -4), "diag": (1, -4), "size": (1, -4),
    "power": (1, -4), "weight": (1, -3), "volume": (1, -3), "qty": (1, -5),
}
# Единицы: (семейство, множитель к базовой единице семейства).
_UNIT_FACTORS = {
    "gb": ("data", 1.0), "tb": ("data", 1024.0), "mb": ("data", 1.0 / 1024.0),
    "g": ("mass", 1.0), "kg": ("mass", 1000.0),
    "ml": ("vol", 1.0), "l": ("vol", 1000.0),
    "mm": ("len", 1.0), "cm": ("len", 10.0), "in": ("len", 25.4),
    "w": ("power", 1.0),
}
# 23.12.2026 (ретест 999i, W7): допуск 0.06 склеивал 55″ и 52″ (5.4%) и
# размеры 42 и 43 (2.3%), хотя rule-слой _dim_conflict требует точности.
# Диагональ — 1% (55 vs 54.6 ещё равны, 55 vs 54 уже нет), размер — точно.
_ATTR_TOL = {"diag": 0.01, "size": 0.0, "weight": 0.02, "volume": 0.02,
             "power": 0.02, "ram": 0.0, "storage": 0.0, "qty": 0.0}


def ab_variant(uid) -> str:
    """A/B-бакет пользователя: 'A' или 'B'. При выключенном AB — 'A'."""
    if not getattr(config, "AB_ENABLED", False):
        return "A"
    try:
        key = "%s:%s" % (getattr(config, "AB_SALT", "kupl-ab-1"), int(uid))
    except (TypeError, ValueError):
        return "A"
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return "B" if int(h[:8], 16) % 2 else "A"


def _card_rules(variant: str = "A") -> str:
    if str(variant).upper() == "B":
        return _CARD_SYSTEM_RULES + _CARD_SYSTEM_RULES_B
    return _CARD_SYSTEM_RULES


def norm_title(text: str) -> str:
    t = (text or "").lower().replace("ё", "е")
    t = re.sub(r"[^a-zа-я0-9+./-]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# Версия промпта/правил классификации: входит в ключи кэша карточек и меток
# kind, чтобы после правки промпта старые решения не перетирали новые.
_PROMPT_VERSION = "2026-12-22-1"


def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def card_key(title: str, variant: str = "A") -> str:
    v = "" if str(variant).upper() != "B" else "B|"
    return "card:" + _h(_PROMPT_VERSION + "|" + v + norm_title(title))


def kind_key(title: str) -> str:
    return "kind:" + _h(_PROMPT_VERSION + "|" + norm_title(title))


def pair_key(title_a: str, title_b: str) -> str:
    a, b = sorted((norm_title(title_a), norm_title(title_b)))
    return "pair:" + _h(a + "||" + b)


# S1 (22.12.2026): версия порогов мэтчинга — часть ключа match_cache;
# менять при пересмотре порогов сравнения (старые записи кэша
# автоматически становятся невалидными — ключ другой).
_THRESHOLDS_VERSION = "2026-12-22-1"


def match_key(name: str, cand_title: str) -> str:
    """S1: ключ кэша вердикта мэтчинга пары: канон-тайтлы источника и
    кандидата + версия промпта + версия порогов."""
    a, b = norm_title(name), norm_title(cand_title)
    return "mc:" + _h(a + "|" + b + "|" + _PROMPT_VERSION
                      + "|" + _THRESHOLDS_VERSION)


def _match_cache_verdict(name: str, cand_title: str) -> str | None:
    """S1: закэшированный вердикт пары ('same'/'other') или None (промах)."""
    try:
        return store.match_cache_get(match_key(name, cand_title))
    except Exception:  # noqa: BLE001
        return None


def _match_cache_store(name: str, cand_title: str, same: bool) -> None:
    """S1: сохранить вердикт пары в кэш мэтчинга."""
    try:
        store.match_cache_set(match_key(name, cand_title),
                              "same" if same else "other")
    except Exception:  # noqa: BLE001
        pass


def concept_key(title: str) -> str:
    """Ключ товара для истории цен (нормализованное название без цвета)."""
    try:
        t = cross._norm_title_no_color(title or "")
    except Exception:  # noqa: BLE001
        t = norm_title(title)
    return "t:" + _h(t or norm_title(title))


def _label_get(key: str):
    try:
        row = store.sem_label_get(key)
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None
    ts, label, src = row
    ttl = int(getattr(config, "SEMANTIC_DECISION_TTL_DAYS", 180)) * 86400
    if src != "human" and time.time() - ts > ttl:
        return None
    return label


def remember_label(key: str, label: str, src: str = "semantic") -> None:
    """Публичная запись метки в память решений (src='human' — навсегда)."""
    try:
        store.sem_label_set(key, label, src)
    except Exception:  # noqa: BLE001
        log.info("semantic: не удалось сохранить метку")


def remember_pair(title_a: str, title_b: str, same: bool,
                  src: str = "human") -> None:
    """Ручная/внешняя разметка пары «тот же товар?» — в память решений."""
    remember_label(pair_key(title_a, title_b), "same" if same else "other", src)


# ---------------- извлечение карточек ----------------

def _norm_card(el) -> dict | None:
    if not isinstance(el, dict):
        return None
    k = _KIND_MAP.get(str(el.get("k") or "").strip().lower())
    if not k:
        return None
    t = str(el.get("t") or "").strip()[:60]
    b = str(el.get("b") or "").strip()[:40]
    m = str(el.get("m") or "").strip()[:40]
    d = str(el.get("d") or "").strip()[:60] if k == "accessory" else ""
    raw_s = el.get("s")
    s: dict[str, str] = {}
    if isinstance(raw_s, dict):
        for kk, vv in list(raw_s.items())[:5]:
            ck = _ATTR_CANON.get(str(kk).strip().lower()[:20], "")
            if not ck:
                continue
            v = str(vv if vv is not None else "").strip()[:32]
            if v and v.lower() not in ("нет", "-", "none", "null"):
                s[ck] = v
    try:
        c = float(el.get("c", 0.8))
    except (TypeError, ValueError):
        c = 0.8
    c = max(0.0, min(1.0, c))
    return {"k": k, "t": t, "b": b, "m": m, "d": d, "s": s, "c": c}


def _parse_cards_json(txt: str) -> list | None:
    if not txt:
        return None
    t = txt.strip()
    t = re.sub(r"^```(?:json)?", "", t, flags=re.I).strip()
    t = re.sub(r"```$", "", t).strip()
    dec = json.JSONDecoder()
    for i, ch in enumerate(t):
        if ch in "[{":
            try:
                obj, _ = dec.raw_decode(t[i:])
            except ValueError:
                continue
            if isinstance(obj, list):
                return obj
            if isinstance(obj, dict):
                for key in ("cards", "items", "result", "data"):
                    if isinstance(obj.get(key), list):
                        return obj[key]
    return None


def _build_prompt(titles: list[str], variant: str = "A") -> str:
    lines = []
    for i, t in enumerate(titles, 1):
        lines.append("%d. «%s»" % (i, str(t or "")[:220]))
    return (_card_rules(variant) + "\n\nНазвания (" + str(len(titles))
            + " шт.):\n" + "\n".join(lines)
            + "\n\nВерни JSON-массив длиной ровно " + str(len(titles))
            + " в том же порядке.")


async def _extract_chunk(titles: list[str],
                         variant: str = "A") -> list[dict | None]:
    out: list[dict | None] = [None] * len(titles)
    if not getattr(config, "SEMANTIC_ENABLED", True) or not verdict.llm_enabled():
        return out
    prompt = _build_prompt(titles, variant)
    mt = max(140, min(900, 80 + 55 * len(titles)))
    try:
        txt = await verdict.llm_chat(
            prompt, temperature=0.0, max_tokens=mt, review=False,
            total_timeout=float(getattr(config, "SEMANTIC_TIMEOUT", 25)))
    except Exception as e:  # noqa: BLE001
        log.info("semantic: LLM ошибка (%s)", type(e).__name__)
        return out
    arr = _parse_cards_json(txt or "")
    if not isinstance(arr, list):
        log.info("semantic: не JSON-массив в ответе (%r)", (txt or "")[:80])
        return out
    for i in range(min(len(titles), len(arr))):
        c = _norm_card(arr[i])
        if c is not None:
            out[i] = c
    return out


async def extract_cards(titles: list[str],
                        variant: str = "A") -> list[dict | None]:
    """Карточки для списка названий: кэш sem_cards + пакетный LLM-вызов.
    Результат выровнен по входу; None — не извлеклось (фолбэк на правила)."""
    n = len(titles)
    out: list[dict | None] = [None] * n
    ttl = int(getattr(config, "SEMANTIC_CARD_TTL_DAYS", 120)) * 86400
    missing: dict[str, list[int]] = {}
    for i, t in enumerate(titles):
        key = card_key(t, variant)
        try:
            got = store.cache_get("sem_cards", "key", key, ttl)
        except Exception:  # noqa: BLE001
            got = None
        if got and isinstance(got[1], dict) and got[1].get("k"):
            out[i] = got[1]
        else:
            missing.setdefault(norm_title(t), []).append(i)
    if not missing:
        return out
    uniq_titles = []
    seen = set()
    for t in titles:
        nt = norm_title(t)
        if nt in missing and nt not in seen:
            seen.add(nt)
            uniq_titles.append(t)
    batch = max(1, int(getattr(config, "SEMANTIC_BATCH_MAX", 8)))
    for j in range(0, len(uniq_titles), batch):
        chunk = uniq_titles[j:j + batch]
        cards = await _extract_chunk(chunk, variant)
        for t, c in zip(chunk, cards):
            if not c:
                continue
            try:
                store.cache_set("sem_cards", "key", card_key(t, variant), c)
            except Exception:  # noqa: BLE001
                pass
            for idx in missing.get(norm_title(t), []):
                out[idx] = c
    return out


def _parse_kind_label(lab) -> dict | None:
    if not lab:
        return None
    parts = str(lab).split(":", 1)
    k = _KIND_MAP.get(parts[0], parts[0])
    try:
        conf = float(parts[1]) if len(parts) > 1 else 0.9
    except ValueError:
        conf = 0.9
    if k in ("product", "accessory", "replica"):
        return {"kind": k, "conf": conf}
    return None


def peek_source_kind(title: str) -> dict | None:
    """Синхронно: только уже закэшированная метка kind (без вызова LLM).
    Нужна быстрому rule-чеку: если LLM ранее уверенно сказала product, правило
    не отказывает в одиночку (22.12.2026)."""
    if not title or not getattr(config, "SEMANTIC_ENABLED", True):
        return None
    try:
        return _parse_kind_label(_label_get(kind_key(title)))
    except Exception:  # noqa: BLE001
        return None


async def source_kind(title: str, variant: str = "A") -> dict | None:
    """Классификация источника: {"kind": product|accessory|replica, "conf"}.
    None — семантика недоступна/низкая уверенность → вызывающий код решает
    прежними детерминированными правилами."""
    if not title or not getattr(config, "SEMANTIC_ENABLED", True):
        return None
    lab = _label_get(kind_key(title))
    if lab:
        parsed = _parse_kind_label(lab)
        if parsed:
            return parsed
    cards = await extract_cards([title], variant)
    c = cards[0] if cards else None
    if not c:
        return None
    kind = c["k"]
    conf = float(c.get("c", 0.8))
    if conf < 0.5:
        return None
    remember_label(kind_key(title), "%s:%.2f" % (kind, conf), "semantic")
    return {"kind": kind, "conf": conf}


# ---------------- оценка «тот же товар» по полям ----------------

def _type_words(t: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-zа-я0-9]+", (t or "").lower().replace("ё", "е")):
        if len(w) >= 3 and w not in _TYPE_STOP:
            out.add(w[:5])
    return out


def _model_set(title: str, card: dict) -> set[str]:
    s = set(cross.model_tokens(title or ""))
    m = str(card.get("m") or "").strip()
    if m:
        mm = re.sub(r"[^a-zа-я0-9]", "", m.lower().replace("ё", "е"))
        if mm in _MODEL_JUNK or len(mm) < 2:
            mm = ""
        if mm:
            s.add(mm)
    return {x for x in s if x not in _MODEL_JUNK}


def _brand_set(title: str, card: dict) -> set[str]:
    try:
        s = set(cross.brand_tokens(title or ""))
    except Exception:  # noqa: BLE001
        s = set()
    b = str(card.get("b") or "").strip().lower()
    if b and re.fullmatch(r"[a-z0-9][a-z0-9 .&-]{1,24}", b):
        s.add(re.sub(r"[^a-z0-9]", "", b))
    return {x for x in s if len(x) >= 3}


def _norm_attr_val(v: str) -> str:
    t = str(v or "").lower().replace("ё", "е").replace(",", ".")
    t = re.sub(r"\s+", " ", t).strip()
    for rx, rep in _UNIT_CANON:
        t = re.sub(rx, rep, t)
    t = re.sub(r"\s+", "", t)
    t = re.sub(r"(\d+)gb", r"\1gb", t)
    return t[:24]


def _parse_attr_num(v: str) -> tuple[float, str] | None:
    """Число+единица из нормализованного значения атрибута: (value, unit)."""
    t = str(v or "").strip().lower()
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*([a-zа-я]+)?", t)
    if not m:
        return None
    try:
        num = float(m.group(1))
    except (TypeError, ValueError):
        return None
    unit = (m.group(2) or "").strip()
    return num, unit


def _attr_equal(key: str, va: str, vb: str) -> bool:
    """Сравнение значений атрибута: точное или числовое с допуском/переводом
    единиц. «15 дюйм» ≠ «12 дюйм», «70 шт» ≠ «1 шт», «16 ГБ» ≡ «16gb»."""
    if va == vb:
        return True
    pa, pb = _parse_attr_num(va), _parse_attr_num(vb)
    if not pa or not pb:
        return False
    na, ua = pa
    nb, ub = pb
    fa, fb = _UNIT_FACTORS.get(ua), _UNIT_FACTORS.get(ub)
    if fa and fb:
        if fa[0] != fb[0]:
            return False
        na2, nb2 = na * fa[1], nb * fb[1]
    elif ua == ub:
        na2, nb2 = na, nb
    else:
        return False
    tol = float(_ATTR_TOL.get(key, 0.02))
    if tol <= 0:
        return abs(na2 - nb2) < 1e-9
    base = max(abs(na2), abs(nb2), 1e-9)
    return abs(na2 - nb2) / base <= tol


def score_pair(src_title: str, cand_title: str,
               sc: dict | None, cc: dict | None) -> tuple[bool | None, str]:
    """Взвешенная оценка пары по извлечённым карточкам.
    True — тот же товар, False — другой, None — спорно (идём в match_check)."""
    if not sc or not cc:
        return None, "no_cards"
    ks, kc = sc.get("k"), cc.get("k")
    # Аксессуар/реплика-кандидат при обычном товаре-источнике — сразу другой.
    if kc == "replica" and ks != "replica":
        return False, "replica"
    if kc == "accessory" and ks == "product":
        return False, "accessory"
    score = 0
    reasons: list[str] = []
    model_same = False
    same_attrs = 0
    attr_conflict = 0
    ms = _model_set(src_title, sc)
    mc = _model_set(cand_title, cc)
    if ms and mc:
        if ms & mc:
            score += 3
            model_same = True
            reasons.append("model+")
        else:
            score -= 6
            reasons.append("model-")
    ts = _type_words(sc.get("t") or "")
    tc = _type_words(cc.get("t") or "")
    if ts and tc:
        if ts & tc:
            score += 2
            reasons.append("type+")
        else:
            score -= 2
            reasons.append("type-")
    bs = _brand_set(src_title, sc)
    bc = _brand_set(cand_title, cc)
    brand_conflict = False
    if bs and bc:
        if bs & bc:
            score += 1
            reasons.append("brand+")
        else:
            score -= 2
            brand_conflict = True
            reasons.append("brand-")
    # 23.12.2026: явные бренды карточек расходятся (Samsung vs Xiaomi) —
    # вето, даже если в тайтлах есть общее слово линейки («Galaxy»). Суббренд
    # вроде Redmi при Xiaomi в названии другой стороны конфликтом не считаем.
    bs_card = re.sub(r"[^a-z0-9]", "", str(sc.get("b") or "").strip().lower())
    bc_card = re.sub(r"[^a-z0-9]", "", str(cc.get("b") or "").strip().lower())
    if len(bs_card) >= 3 and len(bc_card) >= 3 and bs_card != bc_card \
            and not (bs_card in bc_card or bc_card in bs_card
                     or bs_card in bc or bc_card in bs):
        brand_conflict = True
        reasons.append("brand-card-")
    sa, ca = sc.get("s") or {}, cc.get("s") or {}
    for key in _CRITICAL_ATTRS:
        if key not in sa or key not in ca:
            continue
        va, vb = _norm_attr_val(sa[key]), _norm_attr_val(ca[key])
        if not va or not vb:
            continue
        w_plus, w_minus = _ATTR_WEIGHTS.get(key, (1, -4))
        if _attr_equal(key, va, vb):
            score += w_plus
            same_attrs += 1
            reasons.append("attr+:" + key)
        else:
            score += w_minus
            attr_conflict += 1
            reasons.append("attr-:" + key)
    type_same = bool(ts and tc and (ts & tc))
    # Явное расхождение характеристики (память/размер/диагональ) — другой SKU,
    # даже если модель/тип совпали.
    if attr_conflict and not same_attrs and (model_same or type_same):
        return False, " ".join(reasons)
    # 23.12.2026 (W6): конфликт бренда — вето. Раньше model+type+ (+3+2)
    # перевешивали brand− (−2), и «Samsung Galaxy S24» ≡ «Xiaomi Galaxy S24»
    # получало True при score≥1.
    if brand_conflict:
        return False, " ".join(reasons)
    if model_same and score >= 1:
        return True, " ".join(reasons)
    if score >= 3 and same_attrs >= 2:
        return True, " ".join(reasons)
    if score <= -3:
        return False, " ".join(reasons)
    return None, " ".join(reasons) or "weak"


async def check_candidates(name: str, candidates: list[dict],
                           src_params: str = "",
                           fallback=None, variant: str = "A") -> list[bool | None]:
    """Тот ли товар каждый кандидат: память решений → поля карточек →
    фолбэк fallback (обычно verdict.match_check). Итоги запоминаются."""
    n = len(candidates)
    out: list[bool | None] = [None] * n
    if not n:
        return out
    todo: list[int] = []
    for i, c in enumerate(candidates):
        title = str(c.get("title") or "")
        lab = _label_get(pair_key(name, title))
        if lab == "same":
            out[i] = True
        elif lab == "other":
            out[i] = False
        elif title:
            # S1 (22.12.2026): кэш вердиктов мэтчинга — повторная пара не
            # уходит в LLM вовсе (hit → готовый вердикт).
            mv = _match_cache_verdict(name, title)
            if mv == "same":
                out[i] = True
            elif mv == "other":
                out[i] = False
            else:
                todo.append(i)
        # пустой title — оставляем None (как раньше)
    if not todo:
        return out
    if getattr(config, "SEMANTIC_ENABLED", True) and verdict.llm_enabled():
        titles = [name] + [str(candidates[i].get("title") or "") for i in todo]
        cards = await extract_cards(titles, variant)
        sc = cards[0] if cards else None
        if sc:
            for pos, i in enumerate(todo, 1):
                cc = cards[pos] if pos < len(cards) else None
                if not cc:
                    continue
                v, why = score_pair(name, str(candidates[i].get("title") or ""),
                                    sc, cc)
                if v is not None:
                    out[i] = v
                    remember_label(pair_key(name, str(candidates[i].get("title") or "")),
                                   "same" if v else "other", "semantic")
                    log.info("semantic: %s → %s (%s)",
                             str(candidates[i].get("title"))[:50], v, why)
    rest = [i for i in todo if out[i] is None]
    if rest and fallback is not None:
        try:
            res = await fallback(name, [candidates[i] for i in rest],
                                 src_params)
        except Exception as e:  # noqa: BLE001
            log.info("semantic: fallback match_check ошибка (%s)", type(e).__name__)
            res = [None] * len(rest)
        for i, v in zip(rest, res or []):
            out[i] = v
            if v is not None:
                _t = str(candidates[i].get("title") or "")
                remember_label(pair_key(name, _t),
                               "same" if v else "other", "llm")
                # S1: вердикт LLM запоминается в кэше мэтчинга.
                _match_cache_store(name, _t, v)
    return out


# ---------------- история цен ----------------

def price_history_flag(title: str, platform: str | None,
                       price_u) -> tuple[bool, dict]:
    """Подозрительно ли дёшево по накопленной истории цен товара.

    P2: история по ВСЕМ площадкам тоже предохранитель — если на своей
    площадке истории мало, берём общую (platform=None)."""
    days = int(getattr(config, "PRICE_HIST_DAYS", 90))
    min_n = int(getattr(config, "PRICE_HIST_MIN_N", 5))
    try:
        st = store.price_obs_stats(concept_key(title), platform, days)
    except Exception:  # noqa: BLE001
        return False, {"n": 0}
    p = None
    try:
        p = int(price_u) if price_u is not None else None
    except (TypeError, ValueError):
        p = None
    if platform and st.get("n", 0) < min_n:
        try:
            all_st = store.price_obs_stats(concept_key(title), None, days)
            if all_st.get("n", 0) > st.get("n", 0):
                st = all_st
        except Exception:  # noqa: BLE001
            pass
    med = st.get("median") or 0
    flag = bool(p and med and st.get("n", 0) >= min_n and p * 2 < med)
    return flag, st


def wait_or_buy_stats(title: str, price_u, platform: str | None = None) -> dict:
    """«Ждать или брать»: статистика 30/90 дней по всем площадкам (P2)."""
    try:
        p = int(price_u) if price_u is not None else None
    except (TypeError, ValueError):
        p = None
    ck = concept_key(title)
    out: dict = {"price_u": p, "platform": platform,
                 "d30": {"n": 0}, "d90": {"n": 0}, "advice": "unknown"}
    try:
        out["d30"] = store.price_obs_stats(ck, None, 30)
        out["d90"] = store.price_obs_stats(ck, None, 90)
    except Exception:  # noqa: BLE001
        return out
    st = out["d90"] if out["d90"].get("n", 0) >= 3 else out["d30"]
    if not p or st.get("n", 0) < 3 or not st.get("median"):
        return out
    med = float(st["median"])
    mn = float(st.get("min") or med)
    if p <= mn * 1.03:
        out["advice"] = "buy"
        out["why"] = "цена на уровне минимума за период"
    elif p <= med * 0.9:
        out["advice"] = "buy"
        out["why"] = "заметно дешевле обычной цены"
    elif p >= med * 1.1:
        out["advice"] = "wait"
        out["why"] = "цена выше обычной — можно подождать"
    else:
        out["advice"] = "neutral"
        out["why"] = "цена около обычной"
    return out


def record_offers_history(title: str, offers: list[dict],
                          source_price_u=None, source_platform: str = "") -> None:
    """Записать наблюдённые цены по товару (для будущих аномалий и медиан)."""
    if not getattr(config, "SEMANTIC_ENABLED", True):
        return
    try:
        ck = concept_key(title)
        for o in offers or []:
            prices = [t.get("price_u") for t in (o.get("top") or [])]
            if o.get("price_u") is not None:
                prices.append(o["price_u"])
            store.record_price_obs(ck, o.get("platform") or "", prices)
        if source_platform and source_price_u:
            store.record_price_obs(ck, source_platform, [source_price_u])
    except Exception:  # noqa: BLE001
        log.info("semantic: история цен не записана")


# ---------------- P1/P2: фидбек, калибровка, no-name, блокировка пары ----------------

def apply_feedback(title_a: str, title_b: str, verdict: str) -> bool:
    """Применить оценку пользователя к паре: same/other → метка human
    (навсегда в памяти решений), unsure — не запоминаем.
    Возвращает True, если метка записана."""
    v = str(verdict or "").strip().lower()
    if v not in ("same", "other") or not title_a or not title_b:
        return False
    remember_pair(title_a, title_b, v == "same", src="human")
    return True


def block_pair(title_a: str, title_b: str) -> None:
    """Заблокировать пару «не тот же товар» (навсегда, src=human)."""
    remember_pair(title_a, title_b, False, src="human")


def pair_is_blocked(title_a: str, title_b: str) -> bool:
    """Пара уже помечена человеком как «другой товар»?"""
    try:
        return _label_get(pair_key(title_a, title_b)) == "other"
    except Exception:  # noqa: BLE001
        return False


def feedback_dataset(days: int = 7, limit: int = 1000) -> list[dict]:
    """Датасет фидбека за период для недельного разбора/обучения."""
    try:
        rows = store.feedback_list(days, limit)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in rows:
        if not r.get("cand") or not r.get("name"):
            continue
        out.append({"id": r.get("id"), "ts": r.get("ts"),
                    "verdict": r.get("verdict"), "name": r.get("name"),
                    "cand": r.get("cand"), "platform": r.get("platform"),
                    "price_u": r.get("price_u"),
                    "variant": r.get("variant"),
                    "delta_pct": r.get("delta_pct")})
    return out


def feedback_weekly_report(days: int = 7) -> dict:
    """Недельный разбор фидбека: сводка + пары для разметки."""
    try:
        stats = store.feedback_stats(days)
    except Exception:  # noqa: BLE001
        stats = {"total": 0, "by_verdict": {}, "by_platform": {},
                 "by_variant": {}, "same_share": 0.0}
    ds = feedback_dataset(days)
    rejected = [(r["name"], r["cand"]) for r in ds
                if r.get("verdict") == "other"][:30]
    return {"days": days, "stats": stats, "dataset": ds,
            "rejected_pairs": rejected}


def calibrate_thresholds(days: int = 90) -> dict:
    """Калибровка порогов уверенности по фидбеку (P1): чем ниже доля
    подтверждений «тот же товар», тем строже порог добавления отказа."""
    try:
        stats = store.feedback_stats(days)
    except Exception:  # noqa: BLE001
        stats = {"total": 0, "same_share": 0.0}
    base_acc = float(getattr(config, "SEMANTIC_ACC_ADD_MIN", 0.85))
    base_conf = float(getattr(config, "SEMANTIC_CONFLICT_MIN", 0.85))
    total = int(stats.get("total") or 0)
    same_share = float(stats.get("same_share") or 0.0)
    acc, conf = base_acc, base_conf
    if total >= int(getattr(config, "SEMANTIC_CALIBRATE_MIN_N", 20)):
        if same_share < 0.5:
            acc = min(0.97, base_acc + 0.05)
            conf = min(0.97, base_conf + 0.05)
        elif same_share > 0.85:
            acc = max(0.75, base_acc - 0.05)
            conf = max(0.75, base_conf - 0.05)
    out = {"total": total, "same_share": same_share,
           "acc_add_min": round(acc, 3), "conflict_min": round(conf, 3),
           "ts": time.time()}
    try:
        store.setting_set("semantic.calibration", out)
    except Exception:  # noqa: BLE001
        pass
    return out


def get_threshold(name: str, default: float) -> float:
    """Порог из калибровки (если она включена и посчитана) либо default."""
    if not getattr(config, "SEMANTIC_CALIBRATE", True):
        return default
    try:
        cal = store.setting_get("semantic.calibration") or {}
        v = cal.get(name)
        if isinstance(v, (int, float)) and 0.5 <= float(v) <= 1.0:
            return float(v)
    except Exception:  # noqa: BLE001
        pass
    return default


def _no_name_similarity(title_a: str, title_b: str) -> float:
    """Похожесть названий по значимым словам (для no-name без бренда/модели)."""
    def toks(t: str) -> set[str]:
        ws = re.findall(r"[a-zа-яё0-9]+", (t or "").lower().replace("ё", "е"))
        return {w[:6] for w in ws if len(w) >= 3 and w not in _TYPE_STOP}
    a, b = toks(title_a), toks(title_b)
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def identity_unconfirmed(src_title: str, cand_title: str,
                         sc: dict | None = None,
                         cc: dict | None = None) -> bool:
    """Двухступенчатый выбор no-name (P1): тождество не подтверждено
    брендом/моделью — выгоду показываем как ориентировочную с оговоркой."""
    bs = _brand_set(src_title, sc or {})
    bc = _brand_set(cand_title, cc or {})
    ms = _model_set(src_title, sc or {})
    mc = _model_set(cand_title, cc or {})
    has_model = bool(ms & mc) or (not ms and not mc and
                                  bool(cross.model_tokens(src_title or ""))
                                  and bool(cross.model_tokens(cand_title or "")))
    if has_model:
        return False
    if bs and bc and (bs & bc):
        return False
    # Бренд/модель не подтверждены — проверяем текстовую похожесть.
    sim = _no_name_similarity(src_title, cand_title)
    return sim < float(getattr(config, "NO_NAME_MIN_SIM", 0.55))


IDENTITY_DISCLAIMER = ("тождество товара не подтверждено брендом/моделью — "
                       "выгода ориентировочная")
