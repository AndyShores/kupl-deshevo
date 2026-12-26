# -*- coding: utf-8 -*-
"""Авито: разбор объявления и поиск похожих через DOM-релей (relay.py /dom).

Авито — SPA: каталог и карточка рисуются на клиенте, в сыром HTML данных нет.
Поэтому релей навигирует живую вкладку Edge на нужный URL и выполняет JS-сборку
полей из отрисованного DOM (data-marker'ы Авито), возвращая JSON.

Волна 33 — добавочные поля (существующие ключи не меняются):
  item():  condition — "new" | "used" | "unknown" (состояние товара из блока
           параметров «Состояние: …»); condition_raw — исходный текст метки
           ("Б/у", "Новое", …) или None. Нет явной метки → "unknown"/None:
           б/у-товары не скрываются, а честно помечаются (решение владельца).
  search(): у строк добавлены condition, condition_raw, seller_rating,
           seller_reviews — только если явно присутствуют в выдаче, иначе
           None/«unknown» (рейтинг продавца в поиске раньше не читался).
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
from urllib.parse import quote

import aiohttp

import config
import store

log = logging.getLogger("avito_api")


class AvitoError(Exception):
    """Авито недоступен / страница не распознана."""


ITEM_JS = r"""(function(){
  var g=function(m){var e=document.querySelector('[data-marker="'+m+'"]');return e?e.innerText.trim():null;};
  var q=function(s){return document.querySelector(s);};
  var sellerRoot=q('[data-marker="item-view/seller-info"]');
  var stext=sellerRoot?sellerRoot.innerText.replace(/\s+/g,' ').trim():'';
  var rev=stext.match(/(\d[\d\s\u00a0]*)\s*отзыв/i);
  var since=stext.match(/На Авито с ([^·|,]+)/i);
  var rateMeta=q('[itemprop="reviewRating"] meta[itemprop="ratingValue"]');
  var rateSpan=q('.seller-info-rating span');
  // Фото: og:image у Авито застаётся иконкой сайта. Цепочка: первый кадр
  // галереи с живым src (img бывают ленивыми, без src) → любой img →
  // URL img.avito.st/image/… в HTML (стейт SPA) → og:image без иконки.
  var photo=null;
  // Старая цена и бейдж скидки: Авито показывает их при снижении цены
  // продавцом. ВАЖНО: маркер старой цены у Авито с опечаткой — «old-ptrice»
  // (проверено живьём 12.12.2026); на всякий случай проверяем оба написания.
  var od=q('[data-marker="old-ptrice"]')||q('[data-marker="old-price"]');
  var sd=q('[data-marker="sale-discount"]');
  var pick=function(list){
    for(var i=0;i<list.length;i++){
      var s=list[i].src||'';
      if(/avito\.st/i.test(s)) return s;
    }
    return null;
  };
  photo=pick(document.querySelectorAll('[data-marker*="gallery"] img'));
  if(!photo) photo=pick(document.querySelectorAll('img'));
  if(!photo){
    var hm=document.documentElement.innerHTML.match(
      /https:\\?\/\\?[a-z0-9.-]*img\.avito\.st\\?\/image\\?\/[^"'\\\s\\]{10,300}/i);
    if(hm) photo=hm[0].replace(/\\\//g,'/');
  }
  if(!photo){
    var ogi=q('meta[property="og:image"]');
    var c=ogi?(ogi.getAttribute('content')||''):'';
    if(c && !/touch-icon|\/icons\//i.test(c)) photo=c;
  }
  // Волна 33: состояние (новое/б/у). Авито показывает его в блоке параметров;
  // берём только явную метку «Состояние» — нет метки → null (не угадываем).
  var condTxt=null;
  var condEl=q('[data-marker*="condition"]');
  if(condEl) condTxt=(condEl.innerText||'').trim();
  if(!condTxt){
    var pe=q('[data-marker="item-view/item-params"]');
    if(pe){
      var pt=(pe.innerText||'').replace(/\s+/g,' ');
      var cm=pt.match(/Состояние[:\s]*([А-Яа-яЁё\/ \-]{1,30})/);
      if(cm) condTxt=cm[1].trim();
    }
  }
  return JSON.stringify({
    title: ((q('[data-marker="item-view/title-info"]')||{}).innerText||'').trim(),
    photo: photo,
    price_text: g('item-view/item-price'),
    old_price: od ? od.innerText.trim() : null,
    discount_text: sd ? sd.innerText.trim() : null,
    id_text: g('item-view/item-id'),
    date_text: g('item-view/item-date'),
    views_text: g('item-view/total-views'),
    seller: g('seller-info/name'),
    seller_rating: rateMeta ? rateMeta.getAttribute('content') : (rateSpan ? rateSpan.innerText.trim() : null),
    seller_reviews: rev ? rev[1].replace(/\s/g,'') : null,
    seller_since: since ? since[1].trim() : null,
    params: (g('item-view/item-params')||'').slice(0,600),
    desc: (g('item-view/item-description')||'').slice(0,1500),
    has_delivery: !!q('[data-marker="safedeal-item-card"]') ||
                  !!q('[data-marker="delivery-item-button-main"]'),
    condition_raw: condTxt,
    url: location.href
  });})()"""

SEARCH_JS = r"""(function(){
  var out=[];
  document.querySelectorAll('[data-marker="item"]').forEach(function(el){
    var a=el.querySelector('a[itemprop="url"]');
    var n=el.querySelector('[itemprop="name"]');
    var p=el.querySelector('[itemprop="price"]');
    if(!a||!p) return;
    // Волна 33: состояние и продавец — только если явно присутствуют в карточке
    // выдачи; нет данных → null (не угадываем по названию).
    var cond=null;
    var ce=el.querySelector('[data-marker*="condition"]');
    if(ce) cond=(ce.innerText||'').trim();
    else{
      var cm=(el.innerText||'').replace(/\s+/g,' ')
        .match(/Состояние[:\s]*([А-Яа-яЁё\/ \-]{1,30})/);
      if(cm) cond=cm[1].trim();
    }
    var rating=null;
    var rt=el.querySelector('[itemprop="ratingValue"]') ||
           el.querySelector('[data-marker*="rating"]');
    if(rt){
      var rv=(rt.getAttribute?(rt.getAttribute('content')||''):'') ||
             (rt.innerText||'').trim();
      rating=rv.trim()||null;
    }
    var revs=null;
    var rm=(el.innerText||'').match(/(\d[\d\s]*)\s*отзыв/i);
    if(rm) revs=rm[1].replace(/\s/g,'');
    out.push({title:((n?n.textContent:'')||'').trim().slice(0,140),
              price:(p.getAttribute('content')||p.textContent||'').trim(),
              url:a.href.split('?')[0],
              condition:cond,
              seller_rating:rating,
              seller_reviews:revs});
  });
  return JSON.stringify(out);})()"""


def _rub_to_u(text) -> int | None:
    """«1 369 ₽» / «1369» (рубли) → копейки."""
    if text is None:
        return None
    s = str(text)
    m = re.search(r"(\d[\d\s\u00a0]*)\s*₽", s)
    if m:
        return int(re.sub(r"\D", "", m.group(1))) * 100
    digits = re.sub(r"\D", "", s)
    if digits and len(digits) <= 8:
        return int(digits) * 100
    return None


def _to_float(value) -> float | None:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _discount_pct(text) -> int | None:
    """«–45%» / «-45 %» → 45."""
    if text is None:
        return None
    m = re.search(r"(\d{1,3})\s*%", str(text))
    return int(m.group(1)) if m else None


def _to_int(value) -> int | None:
    digits = re.sub(r"\D", "", str(value or ""))
    return int(digits) if digits else None


def _condition_from_raw(raw_text) -> str:
    """Метка состояния → "new" | "used" | "unknown" (волна 33).

    «Новое»/«Новый» → new; «Б/у»/«Бу»/«Used» → used; пусто/прочее → unknown.
    Не угадываем: нет явной метки — unknown (б/у не скрываем, а помечаем).
    """
    s = str(raw_text or "").strip().lower()
    if not s:
        return "unknown"
    if re.search(r"б\s*/?\s*у|used|\bбу\b", s):
        return "used"
    if "нов" in s:
        return "new"
    return "unknown"


def _ensure_item_keys(data: dict) -> dict:
    """Старые записи кэша могут не содержать новых полей — добавляем честно."""
    data.setdefault("condition", "unknown")
    data.setdefault("condition_raw", None)
    return data


def _ensure_search_keys(row: dict) -> dict:
    """Старые записи кэша поиска могут не содержать новых полей."""
    row.setdefault("condition", "unknown")
    row.setdefault("condition_raw", None)
    row.setdefault("seller_rating", None)
    row.setdefault("seller_reviews", None)
    return row


def region_from_url(url: str) -> str:
    """Город из ссылки Авито: /moskva/... → moskva."""
    m = re.search(r"avito\.ru/([a-z0-9_-]{2,40})(?:/|$)", (url or "").lower())
    return m.group(1) if m else "moskva"


def item_id(url: str) -> int | None:
    """ID объявления из ссылки: ..._8197489761."""
    m = re.search(r"_(\d{6,})", url or "")
    return int(m.group(1)) if m else None


_QUERY_STOP = {
    "новый", "новая", "новое", "новые", "оригинал", "оригинальный",
    "копия", "реплика", "люкс", "premium", "премиум", "гарантия",
    "гарантией", "доставка", "срочно", "торг", "бу", "и", "с", "в",
    "на", "по", "для", "от", "до", "год", "года", "году",
}

_ACCESSORY = {
    "чехол", "кейс", "накладка", "пленка", "плёнка", "стекло", "кабель",
    "переходник", "адаптер", "крепление", "держатель", "подставка", "зарядка",
    "case", "cover",
}

_PARTS = {"левый", "правый", "один", "одна", "ухо"}

# Слова, которые не определяют модель (общие категории/совместимость).
_GENERIC = {
    "наушники", "наушник", "беспроводные", "проводные", "гарнитура",
    "bluetooth", "bt", "tws", "для", "телефона", "смартфона", "iphone",
    "android", "оригинал", "оригинальные", "копия", "реплика", "новый",
    "новые", "новое", "качество", "премиум", "premium",
}

# Модификаторы модели: если они есть в исходном названии, должны быть и в кандидате.
# Обратное тоже верно: лишний модификатор у кандидата (Pro Max при запросе Pro) —
# это другая модель, такие предложения не берём.
_MODEL_CRITICAL = {"pro", "max", "plus", "ultra", "mini", "se", "lite",
                   "neo", "gen", "slim"}

_ALNUM_RE = re.compile(r"^(?:([a-zа-яё]+)(\d+)|(\d+)([a-zа-яё]+))$")


def clean_query(title: str, limit: int = 6) -> str:
    """Название → короткий поисковый запрос без маркетингового шума."""
    text = re.sub(r"[«»\"'()\[\]]", " ", title or "")
    text = re.sub(r"\b\d+\s*(?:год|года|году|шт|пара|пар)\b", " ", text.lower())
    words = []
    for w in re.findall(r"[a-zа-яё0-9]+", text):
        if w in _QUERY_STOP:
            continue
        if len(w) == 1 and not w.isdigit():
            continue
        if len(w) == 4 and w.isdigit() and w.startswith("20"):
            continue  # год выпуска — не часть модели
        words.append(w)
    return " ".join(words[:limit])


def _tokens(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-zа-яё0-9]+", (text or "").lower()):
        if w.isdigit() or len(w) >= 2:
            out.add(w)
    return out


def _split_tokens(text: str) -> tuple[set[str], set[str], set[str]]:
    """Слова, цифры и полные токены; слитные коды разбираются (cm712 → cm+712).

    Это нужно, чтобы «CM712» и «CM 712», «S24» и «S 24» считались одним кодом,
    а «3S» не совпадало с «3» (у кандидата нет части «s»).
    """
    full, words, digits = set(), set(), set()
    for w in re.findall(r"[a-zа-яё0-9]+", (text or "").lower()):
        full.add(w)
        m = _ALNUM_RE.match(w)
        if m:
            words.add(m.group(1) or m.group(4))
            digits.add(m.group(2) or m.group(3))
        elif w.isdigit():
            digits.add(w)
        else:
            words.add(w)
    return full, words, digits


def is_similar(title: str, cand_title: str) -> bool:
    """Похоже ли объявление на исходное: та же модель, не аксессуар/деталь."""
    base_full, _, base_digits = _split_tokens(clean_query(title))
    cand_full, cand_words, cand_digits = _split_tokens(cand_title or "")
    for s in (base_digits, cand_digits):
        for y in {d for d in s if len(d) == 4 and d.startswith("20")}:
            s.discard(y)
    if base_digits and not (base_digits & cand_digits):
        return False
    # Критичные модификаторы модели (pro/max/slim/…) — строго с обеих сторон.
    base_crit = base_full & _MODEL_CRITICAL
    cand_crit = cand_full & _MODEL_CRITICAL
    if base_crit - cand_crit:
        return False
    if cand_crit - base_crit:
        return False
    # Слитные коды (cm712, s24, 3s): либо тот же токен, либо все его части.
    for tok in base_full:
        m = _ALNUM_RE.match(tok)
        if not m:
            continue
        if tok in cand_full:
            continue
        letters = m.group(1) or m.group(4)
        nums = m.group(2) or m.group(3)
        if letters in cand_words and nums in cand_digits:
            continue
        return False
    # Значимые слова модели: минимум 1–2 должны найтись в кандидате.
    base_words = {t for t in base_full
                  if not t.isdigit() and t not in _GENERIC and len(t) >= 2}
    need = 1 if len(base_words) <= 2 else 2
    if len(base_words & cand_full) < need:
        return False
    if (_ACCESSORY & cand_full) and not (_ACCESSORY & base_full):
        return False
    if (_PARTS & cand_full) and not (_PARTS & base_full):
        return False
    if "наушник" in cand_full and "наушник" not in base_full:
        return False
    return True


def similar_prices(title: str, items: list[dict],
                   self_url: str | None = None) -> list[int]:
    """Цены объявлений, похожих по названию (совпадение слов и модели)."""
    out = []
    for it in items:
        url = _clean_url(it.get("url") or "")
        if self_url and url == _clean_url(self_url):
            continue
        price_u = it.get("price_u")
        if not price_u:
            continue
        if not is_similar(title, it.get("title") or ""):
            continue
        out.append(int(price_u))
    return out


async def _relay_dom(url: str, js: str, wait_ms: int = 8000) -> str:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                config.RELAY_URL + "/dom",
                json={"url": url, "js": js, "wait_ms": wait_ms},
                timeout=aiohttp.ClientTimeout(
                    total=config.OZON_FETCH_TIMEOUT + wait_ms / 1000),
            ) as r:
                data = await r.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        # TimeoutError — релей завис на тяжёлой странице; Edge перезапустится сам
        raise AvitoError(f"релей недоступен ({type(e).__name__})") from e
    if not data.get("ok"):
        raise AvitoError(str(data.get("error") or "релей вернул ошибку")[:120])
    return str(data.get("value") or "")


def _clean_url(url: str) -> str:
    return url.split("?")[0].split("#")[0].rstrip("/")


async def item(url: str, force: bool = False) -> dict:
    """Разбор объявления по ссылке. Возвращает поля карточки."""
    url = _clean_url(url)
    if "avito.ru/" not in url:
        raise AvitoError("это не ссылка Авито")
    key = hashlib.md5(url.encode("utf-8")).hexdigest()
    if not force:
        hit = store.cache_get("avito_item_cache", "key", key, config.AVITO_ITEM_TTL)
        if hit:
            return _ensure_item_keys(hit[1])
    val = await _relay_dom(url, ITEM_JS, 8000)
    try:
        raw = json.loads(val)
    except ValueError as e:
        raise AvitoError("страница не распознана") from e
    title = html.unescape((raw.get("title") or "").strip())
    if not title:
        raise AvitoError("объявление не распознано (возможно, снято)")
    data = {
        "title": title,
        "price_u": _rub_to_u(raw.get("price_text")),
        "old_price_u": _rub_to_u(raw.get("old_price")),
        "discount_pct": _discount_pct(raw.get("discount_text")),
        "photo": re.sub(r"\s+", "", str(raw.get("photo") or "")) or None,
        "id": re.sub(r"\D", "", raw.get("id_text") or ""),
        "date": (raw.get("date_text") or "").strip(" ·"),
        "views": raw.get("views_text") or "",
        "seller": (raw.get("seller") or "").strip(),
        "seller_rating": _to_float(raw.get("seller_rating")),
        "seller_reviews": _to_int(raw.get("seller_reviews")),
        "seller_since": (raw.get("seller_since") or "").strip(),
        "params": raw.get("params") or "",
        "desc": raw.get("desc") or "",
        "has_delivery": bool(raw.get("has_delivery")),
        "condition": _condition_from_raw(raw.get("condition_raw")),
        "condition_raw": (str(raw.get("condition_raw") or "").strip() or None),
        "url": url,
    }
    store.cache_set("avito_item_cache", "key", key, data)
    return data


# Город → слаг Авито. Авито принимает только латиницу (/moskva, /kazan),
# а юзер вводит город кириллицей через /city (bot._looks_like_city это
# разрешает), поэтому транслитерируем. Волна 4E (аудит C): без этого город
# пользователя молча слетал в «moskva».
#
# Правила: одно слово — транслит (kazan, ufa, rostov-na-donu); несколько слов
# — только по явному списку ниже (иначе «москва тест» уехало бы в несуществующий
# адрес). Неизвестное → "" — вызывающий подставляет фолбэк.
# AVITO_CITY_MAP="сочи=sochi,..." дополняет список без правки кода.
_CITY_TRANSIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})
# Слова-мусор в названии города («Москва и область», «Сочи, Краснодарский край»)
_CITY_NOISE = {"и", "область", "области", "город", "край", "рф", "region"}
# Фолбэк-список многословных городов (метка = слаг Авито), дополняется env'ом.
_CITY_MAP = {
    "санкт-петербург": "sankt-peterburg",
    "нижний новгород": "nizhninovgorod",
    "набережные челны": "naberezhnye-chelny",
    "ростов-на-дону": "rostov-na-donu",
    "усть-лабинск": "ust-labinsk",
    "ёшкар-ола": "yoshkar-ola",
    "йошкар-ола": "yoshkar-ola",
    "южно-сахалинск": "yuzhno-sahalinsk",
    "петропавловск-камчатский": "petropavlovsk-kamchatskiy",
    "ростов": "rostov-na-donu",
    "спб": "sankt-peterburg",
    "spb": "sankt-peterburg",
    "мск": "moskva",
}
# Однословные города: транслит совпадает со слагом Авито буквально. Список
# нужен, чтобы неизвестное слово («мусор») не превращалось в несуществующий
# адрес с пустой выдачей — тогда остаётся прежний поиск по Москве.
# Фолбэк-список с меткой, дополняется env'ом AVITO_CITY_MAP.
_CITY_ONEWORD = (
    "москва", "казань", "новосибирск", "екатеринбург", "челябинск",
    "красноярск", "самара", "уфа", "краснодар", "омск", "воронеж", "пермь",
    "волгоград", "саратов", "тюмень", "тольятти", "ижевск", "барнаул",
    "махачкала", "иркутск", "хабаровск", "владивосток", "ярославль",
    "калининград", "курган", "сочи", "таганрог", "тверь", "магнитогорск",
    "ульяновск", "иваново", "брянск", "белгород", "сургут", "нижневартовск",
    "чита", "смоленск", "люберцы", "подольск", "мытищи", "химки", "королев",
    "домодедово", "грозный", "липецк", "киров", "курск", "орел",
    "владикавказ", "ставрополь", "тамбов", "архангельск", "северодвинск",
    "петрозаводск", "сыктывкар", "норильск", "находка", "уссурийск",
    "мурманск", "череповец", "владимир", "калуга", "рязань", "тула",
    "астрахань", "оренбург", "орск", "пенза", "новороссийск", "балашиха",
    "реутов", "видное", "железноводск", "кисловодск", "пятигорск",
    "минводы", "ессентуки", "невинномысск", "шахты", "волгодонск",
    "миасс", "салават", "стерлитамак", "октябрьский", "междуреченск",
    "прокопьевск", "киселевск", "бердск", "иским", "новочебоксарск",
    "чебоксары", "саранск", "коломна", "серпухов", "электросталь",
    "щелково", "фрязино", "пушкино", "звенигород", "клин", "дмитров",
    "геленджик", "армавир", "апшеронск", "лабинск", "тимашевск", "крымск",
    "абинск", "туапсе", "адыгейск", "майкоп", "удачный", "губкинский",
    "нягань", "ноябрьск", "муровид", "радужный", "котельник",
)
_TOP_SLUGS = frozenset(w.strip().translate(_CITY_TRANSIT) for w in _CITY_ONEWORD)


def _city_map() -> dict[str, str]:
    extra = getattr(config, "AVITO_CITY_MAP", "") or ""
    out = dict(_CITY_MAP)
    for pair in extra.split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            k, v = k.strip().lower(), v.strip().lower()
            if k and v:
                out[k] = v
    return out


def _extra_slugs() -> frozenset[str]:
    """Слаги из списка и env'а (чтобы латиницу «sankt-peterburg» узнавали)."""
    return frozenset(v for v in _city_map().values())


def city_slug(text: str) -> str:
    """«Казань» → «kazan», «Нижний Новгород» → «nizhninovgorod»,
    «Санкт-Петербург» → «sankt-peterburg», «Москва и область» → «moskva»,
    «москва тест» → "" (неизвестный город, фолбэк у вызывающего).
    """
    t = (text or "").strip().lower()
    if not t:
        return ""
    parts = [p.strip("-") for p in re.split(r"[^a-zа-яё-]+", t)
             if p.strip("-") and p.strip("-") not in _CITY_NOISE]
    if not parts:
        return ""
    norm = "-".join(parts) if len(parts) > 1 else parts[0]
    norm = norm.replace("--", "-")
    known = _city_map()
    # многословные ищутся в списке и через дефис, и через пробел
    for key in (norm, " ".join(parts)):
        if key in known:
            return known[key]
    slug = norm.translate(_CITY_TRANSIT)
    slug = re.sub(r"-{2,}", "-", slug)
    slug = re.sub(r"[^a-z0-9-]", "", slug).strip("-")
    if not slug or not re.fullmatch(r"[a-z0-9-]{2,40}", slug):
        return ""
    # Город принимается, только если он есть в списках (или добавлен env'ом):
    # неизвестное слово дало бы несуществующую страницу и пустую выдачу.
    if slug in _TOP_SLUGS or slug in _extra_slugs():
        return slug
    return ""


async def search(query: str, limit: int = 30, force: bool = False,
                 region: str = "moskva") -> list[dict]:
    """Поиск похожих объявлений по тексту.

    Возвращает [{title, price_u, url, condition, condition_raw,
    seller_rating, seller_reviews}] (волна 33: последние четыре — новые;
    None/«unknown», если в выдаче их нет).
    """
    query = (query or "").strip()[:80]
    if not query:
        return []
    slug = city_slug(region)
    if not slug:
        if (region or "").strip() and region != "moskva":
            log.info("avito: город %r не распознан → фолбэк moskva", region)
        slug = "moskva"
    region = slug
    key = hashlib.md5(f"{region}|{query.lower()}".encode("utf-8")).hexdigest()
    if not force:
        hit = store.cache_get("avito_search_cache", "key", key,
                              config.AVITO_SEARCH_TTL)
        if hit:
            return [_ensure_search_keys(x)
                    for x in hit[1].get("items", []) if isinstance(x, dict)][:limit]
    url = f"{config.AVITO_BASE}/{region}?q={quote(query)}"
    val = await _relay_dom(url, SEARCH_JS, 8000)
    try:
        arr = json.loads(val)
    except ValueError:
        arr = []
    items = []
    for it in arr:
        if not isinstance(it, dict):
            continue
        price_u = _rub_to_u(it.get("price"))
        u = _clean_url(it.get("url") or "")
        if not u or not price_u:
            continue
        items.append({"title": html.unescape(it.get("title") or "")[:140],
                      "price_u": price_u, "url": u,
                      "condition": _condition_from_raw(it.get("condition")),
                      "condition_raw": (str(it.get("condition") or "").strip() or None),
                      "seller_rating": _to_float(it.get("seller_rating")),
                      "seller_reviews": _to_int(it.get("seller_reviews"))})
    store.cache_set("avito_search_cache", "key", key, {"items": items})
    return items[:limit]