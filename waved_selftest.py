# -*- coding: utf-8 -*-
"""waved_selftest — Волна D (R3 quickwins, 25.12.2026).

Новые кейсы приёмки по quickwins_impl_spec.md (24.12.2026):
  win1 brand_aliases: brand_tokens("Хонор 600 Lite") & brand_tokens("Honor 600 Lite")
  win2 get_threshold: калибровка acc_add_min читается из semantic.calibration
  win3 model-code gate: _similar("43\" DLED 43NU800B6LC", "LG 43NU800B6LC")
  win4 generic target: _similar("Жилет Patagonia утеплённый,черный", "Жилет Patagonia")
  win5 accessory+state: is_source_accessory("Электроголова …"), _state_level("уцен")
"""
import sys

import cross
import strategies


def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL") + f"  {name}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def main() -> int:
    ok = True

    # --- win1: brand_aliases (Хонор↔Honor через YAML-таблицу) ---
    t1 = cross.brand_tokens("Хонор 600 Lite")
    t2 = cross.brand_tokens("Honor 600 Lite")
    ok &= check("win1: brand_tokens Хонор/Honor пересекаются",
                bool(t1 & t2), f"{sorted(t1)} vs {sorted(t2)}")

    # --- win2: get_threshold читает feedback-калибровку ---
    import config
    import semantic
    import store
    saved_cal = None
    saved_calib = getattr(config, "SEMANTIC_CALIBRATE", None)
    try:
        try:
            saved_cal = store.setting_get("semantic.calibration")
        except Exception:  # noqa: BLE001
            saved_cal = None
        config.SEMANTIC_CALIBRATE = True
        store.setting_set("semantic.calibration",
                          {"acc_add_min": 0.9, "conflict_min": 0.9, "ts": 0.0})
        acc = semantic.get_threshold("acc_add_min", 0.85)
        conf = semantic.get_threshold("conflict_min", 0.85)
        ok &= check("win2: get_threshold acc_add_min=0.9 из калибровки",
                    abs(acc - 0.9) < 1e-9, f"acc={acc}")
        ok &= check("win2: get_threshold conflict_min=0.9 из калибровки",
                    abs(conf - 0.9) < 1e-9, f"conf={conf}")
        # кандидат kind=accessory conf=0.87 при пороге 0.9 → отклонён
        ok &= check("win2: accessory conf=0.87 < 0.9 отклонён", 0.87 < acc)
    finally:
        try:
            store.setting_set("semantic.calibration", saved_cal or {})
        except Exception:  # noqa: BLE001
            pass
        if saved_calib is not None:
            config.SEMANTIC_CALIBRATE = saved_calib

    # --- win3: точный модельный код при отсутствующем бренде одной стороны ---
    ok &= check("win3: _similar 43NU800B6LC (DLED без бренда vs LG)",
                cross._similar('43" Телевизор DLED 43NU800B6LC, 4K UHD Smart TV',
                               'LG Телевизор 43NU800B6LC 43″ 4K UHD') is True)

    # --- win4: общий target без модификаторов ---
    ok &= check("win4: _similar Жилет Patagonia (модификаторы источника сняты)",
                cross._similar("Жилет Patagonia утеплённый,черный",
                               "Жилет Patagonia") is True)

    # --- win5: аксессуар электроголова + состояние «уцен» ---
    ok &= check("win5: is_source_accessory Электроголова",
                strategies.is_source_accessory("Электроголова Dyson V8 V11") is True)
    ok &= check("win5: _state_level «Товар уцен» == 0",
                cross._state_level("Товар уцен") == 0)
    ok &= check("win5: _state_level «Товар уцененный» == 0",
                cross._state_level("Товар уцененный") == 0)

    # --- win5 (golden FP fixes): мини-конфликт косметики + асимметричный «уцен» ---
    ok &= check("golden: _mini_conflict Сенсибио тревел vs 100 мл",
                cross._mini_conflict(
                    "Вода мицеллярная Сенсибио Sensibio H2O- тревел версия",
                    "Биодерма Вода мицеллярная Сенсибио H2O / Sensibio H2O, 100 мл") is True)
    ok &= check("golden: _mini_conflict Сенсибио 100 мл vs 100 мл",
                cross._mini_conflict(
                    "Вода мицеллярная Сенсибио H2O Sensibio H2O 100 мл",
                    "Биодерма Вода мицеллярная Сенсибио H2O / Sensibio H2O, 100 мл") is False)
    ok &= check("golden: _state_conflict Jet 85S unspecified vs уценённый",
                cross._state_conflict(
                    "Вертикальный пылесос Jet 85S",
                    "Пылесос вертикальный Samsung Jet 85S VS70H25WFT/EV изумрудный "
                    "с подсветкой на щётке. Товар уцененный") is True)
    ok &= check("golden: _state_conflict активированный vs unspecified",
                cross._state_conflict("смартфон активированный", "смартфон") is False)
    ok &= check("golden: _state_conflict восстановленный vs восстановленный",
                cross._state_conflict(
                    "iPhone 13 128 ГБ, восстановленный",
                    "Восстановленный Apple iPhone 13 4/128 ГБ") is False)

    # --- L15: экранирование запроса в заголовке deals-поста (HTML parse-mode) ---
    import content_gen
    post = content_gen.format_deals_post(
        [{"nm": 1, "name": "Тест", "price_u": 10000, "old_u": 0,
          "discount_pct": 0, "rating": 0, "feedbacks": 0}],
        query='<script>A&D "бренд"')
    ok &= check("L15: <script> в query экранирован в заголовке",
                post is not None and "<script>" not in post["title"]
                and "&lt;script&gt;" in post["title"],
                post["title"] if post else "None")
    ok &= check("L15: & экранирован в заголовке и в HTML-тексте поста",
                post is not None and "A&amp;D" in post["title"]
                and "A&amp;D" in post["text"], "")

    # --- L16: WARNING об артефактах = ключ товара + найденные слова; дедуп ---
    import logging
    import verdict
    verdict._ARTIFACT_WARNED.clear()
    records: list[logging.LogRecord] = []

    class _Cap(logging.Handler):
        def emit(self, record):
            records.append(record)

    vlog = logging.getLogger("verdict")
    _h = _Cap()
    vlog.addHandler(_h)
    _old_level = vlog.level
    vlog.setLevel(logging.DEBUG)
    try:
        pkey = verdict._artifact_product_key("Товар Тест (бренд X).")
        words = ["Flickr"]
        lvl1 = verdict._log_artifact_warning("tesla", pkey, words)
        warns1 = [r for r in records if r.levelno == logging.WARNING]
        ok &= check("L16: первая детекция → WARNING",
                    lvl1 == "warning" and len(warns1) == 1)
        ok &= check("L16: WARNING содержит ключ товара и найденное слово",
                    len(warns1) == 1 and pkey in warns1[0].getMessage()
                    and "Flickr" in warns1[0].getMessage(),
                    warns1[0].getMessage() if warns1 else "")
        lvl2 = verdict._log_artifact_warning("tesla", pkey, words)
        warns2 = [r for r in records if r.levelno == logging.WARNING]
        dbg2 = [r for r in records if r.levelno == logging.DEBUG]
        ok &= check("L16: повтор (тот же ключ+вызов) → DEBUG, без 2-го WARNING",
                    lvl2 == "debug" and len(warns2) == 1 and len(dbg2) >= 1,
                    f"warns={len(warns2)} debug={len(dbg2)}")
        lvl3 = verdict._log_artifact_warning("tesla4070", pkey, words)
        warns3 = [r for r in records if r.levelno == logging.WARNING]
        ok &= check("L16: другой LLM-вызов → снова WARNING",
                    lvl3 == "warning" and len(warns3) == 2)
    finally:
        vlog.removeHandler(_h)
        vlog.setLevel(_old_level)
        verdict._ARTIFACT_WARNED.clear()

    # --- AGE-FIX (wave-d-review): age-токены в generic-target relaxation ---
    ok &= check("agefix: _age_tokens «детские» ≠ пусто",
                bool(cross._age_tokens("Кроссовки Nike детские")))
    ok &= check("agefix: _age_tokens «взрослые» ≠ пусто",
                bool(cross._age_tokens("Кроссовки Nike взрослые")))
    ok &= check("agefix: _age_tokens generic «Кроссовки Nike» пусто",
                not cross._age_tokens("Кроссовки Nike"))
    # латинские teens/children/adults (мн. ч.) — закрытие LOW-гэпа ревью D2
    ok &= check("agefix: _age_tokens лат. teens/children/adults ≠ пусто",
                all(cross._age_tokens(t) for t in (
                    "Nike shoes teens", "Kids children shoes",
                    "Adults running shoes")))
    ok &= check("agefix: teens не срабатывает на подстроку (canteens)",
                not cross._age_tokens("Nike canteens"))

    # --- win4-fix (25.12): generic-target relaxation не даёт новым словам/
    # цифро-кодам кандидата и не теряет честные пары, где бренд только у цели
    for _t, _c in (
        ("Куртка The North Face зимняя двухсторонняя",
         "Пуховик The North Face Мука"),
        ("Крем для лица Olay сияющая и ухоженная кожа, ниацинамид, вит…",
         "Olay ночной крем regenerist retinol24"),
        ("Samba Og Детские Повседневные Кроссовки",
         "Кроссовки SAMBA OG B75807"),
    ):
        ok &= check("win4-fix: FP отклонён: %s" % _t[:32],
                    cross._similar(_t, _c) is not True,
                    f"verdict={cross._similar(_t, _c)}")
    for _t, _c in (
        ("Soft Крем для лица, рук и тела Интенсивный увлажняющий, 200м…",
         "Nivea Soft Увлажняющий крем 200 мл"),
        ("Умный чайник Smart Electric Kettle 2 EU",
         "Чайник электрический Xiaomi Mi Electric Kettle 2"),
        ("Эспрессо кофемашина Magnifica S ECAM 22.110.B",
         "Кофемашина автоматическая DeLonghi ECAM 22.110.B"),
        ("Кроссовки детские New Balance 530",
         "Кроссовки New Balance 530"),
    ):
        ok &= check("win4-fix: честная пара сохранена: %s" % _t[:32],
                    cross._similar(_t, _c) is True,
                    f"verdict={cross._similar(_t, _c)}")
    # kid-vs-adult отвергнут: age-токен кандидата «взрослые» блокирует
    # relaxation, «детские» источника остаётся в sig → strict-гейт не проходит.
    _v = cross._similar("Кроссовки Nike детские", "Кроссовки Nike взрослые")
    ok &= check("agefix: kid-vs-adult отвергнут (verdict не True)",
                _v is not True, f"verdict={_v}")

    print("RESULT:", "ALL PASS" if ok else "FAILURES PRESENT")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
