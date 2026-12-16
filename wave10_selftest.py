# -*- coding: utf-8 -*-
"""Волна 10 (kurtki): капюшон, год-версия модели, вариант (бомбер/парка).

Правила симметричные (конфликт только когда параметр назван у обеих сторон).
"""
import sys, io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, r"C:\Users\Andy\AppData\Local\Temp\opencode\kupl-dev")
import cross  # noqa

fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s %s" % ("OK" if ok else "FAIL", name))


# --- 1. Капюшон ---
check("hood state: без капюшона → 0", cross._hood_state("Куртка зимняя без капюшона"), 0)
check("hood state: с капюшоном → 1", cross._hood_state("Зимняя утепленная куртка с капюшоном"), 1)
check("hood state: не указан → -1", cross._hood_state("Куртка зимняя утепленная"), -1)
check("hood conflict: без vs с → True",
      cross._hood_conflict("Куртка зимняя без капюшона", "Зимняя утепленная куртка с капюшоном"), True)
check("hood conflict: с vs с → False",
      cross._hood_conflict("Куртка зимняя с капюшоном", "Куртка зимняя с капюшоном"), False)
check("hood conflict: однобоко → False",
      cross._hood_conflict("Куртка зимняя без капюшона", "Куртка зимняя утепленная"), False)

# --- 2. Год-версия модели ---
check("kurtki years: 1996", cross._kurtki_years("Куртка The North Face M 1996 Retro Nuptse Jacket"), {"1996"})
check("kurtki years: 92 → 1992", cross._kurtki_years("Куртка M 92 Low-Fi Hi-Tek Nuptse Jacket"), {"1992"})
check("kurtki year conflict: 92 vs 1996 → True",
      cross._kurtki_year_conflict("Куртка M 92 Low-Fi Hi-Tek Nuptse Jacket",
                                  "Куртка The North Face M 1996 Retro Nuptse Jacket"), True)
check("kurtki year conflict: оба 1996 → False",
      cross._kurtki_year_conflict("Куртка The North Face M 1996 Retro Nuptse Jacket",
                                  "Пуховик The North Face M 1996 Retro Nuptse Jacket"), False)
check("kurtki year conflict: однобоко → False",
      cross._kurtki_year_conflict("Куртка The North Face Nuptse",
                                  "Куртка The North Face M 1996 Retro Nuptse Jacket"), False)

# --- 3. Вариант модели ---
check("kurtki variant: bomber", cross._kurtki_variants("Куртка The North Face MCMURDO BOMBER"), {"bomber"})
check("kurtki variant conflict: bomber vs parka → True",
      cross._kurtki_variant_conflict("Куртка The North Face MCMURDO BOMBER",
                                     "Парка The North Face McMurdo NF0A5GJF-BRI"), True)
check("kurtki variant conflict: bomber vs bomber → False",
      cross._kurtki_variant_conflict("Куртка The North Face MCMURDO BOMBER",
                                     "Пуховик M MCMURDO BOMBER"), False)
check("kurtki variant conflict: однобоко → False",
      cross._kurtki_variant_conflict("Куртка The North Face MCMURDO",
                                     "Куртка The North Face MCMURDO BOMBER"), False)

# --- 4. Интеграция: _similar ---
PAIRS = [
    ("Куртка зимняя без капюшона",
     "Зимняя утепленная куртка с капюшоном", False, "капюшон: без ↔ с"),
    ("Куртка The North Face M 1996 Retro Nuptse Jacket",
     "Куртка M 92 Low-Fi Hi-Tek Nuptse Jacket", False, "Nuptse 1996 ↔ 92"),
    ("Куртка The North Face M 1996 Retro Nuptse Jacket",
     "Пуховик The North Face M 1996 Retro Nuptse Jacket", True, "1996 у обеих — тот же"),
    ("Куртка The North Face MCMURDO BOMBER",
     "Парка The North Face McMurdo NF0A5GJF-BRI", False, "McMurdo Bomber ↔ Parka"),
    ("Куртка The North Face MCMURDO BOMBER",
     "Пуховик M MCMURDO BOMBER", True, "Bomber у обеих"),
    ("Парка The North Face McMurdo NF0A5GJF-BRI",
     "Пуховик The North Face M MCMURDO PARKA", True, "McMurdo Parka у обеих"),
    # контроль: обычные куртки не ломаются
    ("Куртка Columbia Watertight II",
     "Куртка Columbia Columbia Watertight II jacket", True, "Watertight II — тот же"),
]
for src, cand, want, note in PAIRS:
    got = cross._similar(src, cand)
    check("%s (same=%s want=%s)" % (note, got, want), got, want)

# --- 5. Регрессия: пол парфюмерии (волна 8A) ---
check("gender: Pour Homme vs Pour Femme → True",
      cross._gender_conflict("Dior Sauvage Pour Homme 100ml",
                             "Dior Sauvage Pour Femme 100ml"), True)
check("gender: оба Pour Homme → False",
      cross._gender_conflict("Dior Sauvage Pour Homme 100ml",
                             "Dolce Pour Homme 100ml"), False)
check("gender: женские vs для женщин → False (канон)",
      cross._gender_conflict("Духи женские Coco Mademoiselle 50мл",
                             "Chanel Парфюмерная вода для женщин Coco Mademoiselle, 50 мл"), False)
check("gender: унисекс нейтрален",
      cross._gender_conflict("унисекс Montale intense cafe 100мл",
                             "Montale Вода парфюмерная Intense Cafe 100 мл"), False)

# --- 6. Регрессия: слова пола больше не требуются строгим гейтом ---
check("strict gate: женские не требуется",
      cross._strict_title_match("Духи женские оригинал Good Girl 80мл",
                                "Carolina Herrera Вода парфюмерная Good Girl 80 мл"), True)

print("FAILS=%d" % fails)
sys.exit(1 if fails else 0)
