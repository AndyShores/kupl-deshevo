# -*- coding: utf-8 -*-
r"""Самотест волны 5Г (16.12.2026): команда /income — доход владельца.

Проверяется:
  1) не владельцу команда не отвечает доходом (только отказ);
  2) при TAKPRODAM_ENABLED=0 — понятное «модуль выключен», без обращения к API;
  3) при включённом модуле формат сводки: начислено/подтверждено/в ожидании/
     до выплаты + порог; награда покупателю нигде не выводится;
  4) сбой API не роняет бота (вежливый ответ вместо трейса).

Запуск: python wave5G_selftest.py   (в корне проекта)
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot            # noqa: E402
import config         # noqa: E402
import takprodam      # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


class Msg:
    """Минимальная заглушка Message: нужен from_user.id и answer()."""

    def __init__(self, uid: int):
        self.from_user = type("U", (), {"id": uid})()
        self.texts: list[str] = []

    async def answer(self, text: str, **kw) -> None:
        self.texts.append(text)


def admin_id() -> int:
    ids = config.get_admin_ids()
    return ids[0] if ids else 1


def run(coro):
    return asyncio.run(coro)


def main():
    real_enabled = takprodam.enabled
    real_summary = takprodam.income_summary

    # 1. не владелец
    m = Msg(admin_id() + 999999)
    run(bot.cmd_income(m))
    check("не владельцу — отказ без цифр дохода",
          len(m.texts) == 1 and "владельц" in m.texts[0] and "₽" not in m.texts[0],
          m.texts[0] if m.texts else "нет ответа")

    # 2. выключенный модуль по умолчанию
    takprodam.enabled = lambda: False
    m = Msg(admin_id())
    run(bot.cmd_income(m))
    check("TAKPRODAM_ENABLED=0 — модуль выключен, без ₽",
          len(m.texts) == 1 and "выключен" in m.texts[0] and "₽" not in m.texts[0],
          m.texts[0] if m.texts else "нет ответа")

    # 3. включённый модуль — формат сводки
    takprodam.enabled = lambda: True

    async def fake_summary():
        return {"rows": 7, "total_u": 165000, "approved_u": 100000,
                "pending_u": 65000, "payout_min_u": 300000}

    takprodam.income_summary = fake_summary
    m = Msg(admin_id())
    run(bot.cmd_income(m))
    t = m.texts[0] if m.texts else ""
    check("сводка: заголовок", "Доход" in t, t[:60])
    check("сводка: начислено/подтверждено/в ожидании",
          "Начислено" in t and "Подтверждено" in t and "В ожидании" in t)
    check("сводка: 1 650 ₽ и 1 000 ₽ и 650 ₽",
          "1 650 ₽" in t and "1 000 ₽" in t and "650 ₽" in t, t)
    check("сводка: остаток до выплаты 2 000 ₽ (порог 3 000 ₽)",
          "2 000 ₽" in t and "3 000 ₽" in t)
    check("награда покупателю НЕ выводится",
          "покупател" not in t.lower() and "награда" not in t.lower())

    # 4. сбой API — вежливый ответ
    async def boom():
        raise RuntimeError("network down")

    takprodam.income_summary = boom
    m = Msg(admin_id())
    run(bot.cmd_income(m))
    check("сбой API — вежливый ответ, без трейса",
          len(m.texts) == 1 and "не ответил" in m.texts[0],
          m.texts[0] if m.texts else "нет ответа")

    takprodam.enabled = real_enabled
    takprodam.income_summary = real_summary

    print()
    print(f"ИТОГО падений: {len(FAILS)}")
    for f in FAILS:
        print(f"  FAIL: {f}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())