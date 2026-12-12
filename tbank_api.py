# -*- coding: utf-8 -*-
"""Эквайринг Т-Банка (Тинькофф) API v2: Init / GetState / Cancel.

Тестовый и боевой терминалы отличаются только данными из .env
(TBANK_TERMINAL_KEY / TBANK_PASSWORD) — ничего не хардкодим.
Подпись запроса по документации банка: значения всех полей запроса, кроме
Token, сортируются по алфавиту ключей, конкатенируются без разделителей,
в конец добавляется пароль терминала, берётся SHA-256 (hex).
Платёж проходит на платёжной странице банка (PaymentURL из Init): карты и
СБП; боту остаётся poll'ить GetState до CONFIRMED.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging

import aiohttp

import config

log = logging.getLogger("tbank")

BASE = "https://securepay.tinkoff.ru/v2"

# Статусы платежа (API v2)
ST_CONFIRMED = "CONFIRMED"
ST_FAILED = ("REJECTED", "CANCELED", "DEADLINE_EXPIRED", "REVERSED",
             "REFUNDED", "PARTIAL_REFUNDED")


class TbankError(Exception):
    """Т-Банк недоступен / ответил ошибкой."""


def enabled() -> bool:
    """Рублёвые кнопки показываем только при заданных данных терминала."""
    return bool(config.TBANK_TERMINAL_KEY and config.TBANK_PASSWORD)


def _sign(params: dict, password: str) -> str:
    # Алгоритм v2: в словарь добавляется Password, ключи сортируются по
    # алфавиту СОВМЕСТНО (Password встаёт перед TerminalKey), значения
    # конкатенируются, берётся SHA-256. ВАЖНО: пароль НЕ дописывается в
    # конец строки — старый вариант v1 даёт другой хэш и ошибку 204
    # (пара владельца из ЛК была верной, 12.12.2026). Вложенные объекты
    # (Receipt/Items/DATA/Shops) в подпись не входят; булевы значения —
    # строками true/false в нижнем регистре.
    skip = {"Token", "Receipt", "Data", "DATA", "Shops"}

    def sv(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        return str(v)

    data = {k: sv(params[k]) for k in params if k not in skip}
    data["Password"] = password
    return hashlib.sha256(
        "".join(str(data[k]) for k in sorted(data)).encode("utf-8")).hexdigest()


async def _post(method: str, params: dict) -> dict:
    p = dict(params)
    p["TerminalKey"] = config.TBANK_TERMINAL_KEY
    p["Token"] = _sign(p, config.TBANK_PASSWORD)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{BASE}/{method}", json=p,
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                data = await r.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise TbankError(f"сеть: {type(e).__name__}") from e
    if not isinstance(data, dict) or not data.get("Success"):
        raise TbankError(str((data or {}).get("Message")
                             or (data or {}).get("ErrorCode")
                             or "ответ без Success")[:120])
    return data


async def init(order_id: str, amount_k: int, description: str = "",
               email: str = "") -> dict:
    """Создать платёж на amount_k копеек. Возвращает {PaymentId, PaymentURL}.

    email — на него Т-Банк пришлёт чек (54-ФЗ; терминал владельца требует
    Receipt в каждом Init — без него ErrorCode 309)."""
    p: dict = {"OrderId": str(order_id)[:64], "Amount": int(amount_k),
               "Language": "ru"}
    if description:
        p["Description"] = description[:120]
    p["Receipt"] = {
        "Taxation": config.TBANK_TAXATION,
        "Items": [{
            "Name": (description or f"Заказ {order_id}")[:128],
            "Price": int(amount_k),
            "Quantity": 1,
            "Amount": int(amount_k),
            "PaymentMethod": "full_prepayment",
            "PaymentObject": "service",
            "Tax": config.TBANK_TAX,
        }],
    }
    if email:
        p["Receipt"]["Email"] = email[:64]
    return await _post("Init", p)


async def get_state(payment_id: int) -> str:
    """Текущий статус платежа: NEW/…/CONFIRMED/REJECTED/REVERSED/…"""
    data = await _post("GetState", {"PaymentId": int(payment_id)})
    return str(data.get("Status") or "")


async def get_qr(payment_id: int, data_type: str = "PAYLOAD") -> str:
    """Сформировать динамический QR СБП: возвращает payload (ссылка NSPK).

    datatype=PAYLOAD — строка для QR-генератора (её рисуем сами в боте).
    datatype=IMAGE — готовая картинка base64 на стороне банка.
    """
    data = await _post("GetQr", {"PaymentId": int(payment_id),
                                 "DataType": data_type,
                                 "PaymentMethod": "SBP"})
    return str(data.get("Data") or "")


async def sbp_pay_test(payment_id: int, expired: bool = False,
                       rejected: bool = False) -> dict:
    """Тестовый терминал: эмуляция оплаты СБП (успех/таймаут/отказ).

    Для боевого терминала не вызывать — это только тестовая среда.
    """
    return await _post("SbpPayTest", {"PaymentId": int(payment_id),
                                      "IsDeadlineExpired": expired,
                                      "IsRejected": rejected})


async def cancel(payment_id: int, amount_k: int | None = None) -> str:
    """Отмена/возврат (полный или частичный). Возвращает новый статус."""
    p: dict = {"PaymentId": int(payment_id)}
    if amount_k:
        p["Amount"] = int(amount_k)
    data = await _post("Cancel", p)
    return str(data.get("Status") or "")
