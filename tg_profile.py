# -*- coding: utf-8 -*-
"""Презентабельное оформление профиля купл-бота: имя, short description, description.
Верификационный код TakProdam сохраняется в описании (площадка на модерации)."""
import asyncio, io, json, sys
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
import aiohttp
from aiohttp_socks import ProxyConnector

PROXY = "socks5://127.0.0.1:10808"
SECRETS = r"C:\Users\Andy\Documents\Проект по умолчанию\secrets\bots-tokens-2026-12.txt"

NAME = "Купи дешевле — цены WB и Ozon"

SHORT = ("Найду тот же товар дешевле на Wildberries и Ozon, проверю отзывы "
         "на накрутки и подскажу: брать сейчас или подождать.")

DESC = (
    "Пришли ссылку на товар Wildberries или Ozon либо артикул WB — сравню "
    "цены всех продавцов этого же товара, найду минимальную, проверю отзывы "
    "на накрутки и дам честный вердикт: брать сейчас или подождать снижения.\n\n"
    "Умею: поиск лучшей цены по всем продавцам, риск-флаги отзывов, подбор "
    "товара по запросу и слежение за ценой — сообщу, когда подешевеет.\n\n"
    "Бесплатно и без регистрации. Работаю с Wildberries и Ozon.\n\n"
    "8fa4088b-4443-4d06-99dd-99b34b51f0d9"
)

tok = None
for line in open(SECRETS, encoding="utf-8"):
    if line.startswith("kupl_deshevo_bot"):
        tok = line.split(":", 1)[1].strip()
base = "https://api.telegram.org/bot%s/" % tok

print("lens:", len(NAME), len(SHORT), len(DESC))
assert len(NAME) <= 64 and len(SHORT) <= 120 and len(DESC) <= 512, "limit!"


async def main():
    conn = ProxyConnector.from_url(PROXY)
    async with aiohttp.ClientSession(connector=conn) as s:
        for m in ("getMyName", "getMyDescription", "getMyShortDescription"):
            async with s.get(base + m, timeout=aiohttp.ClientTimeout(total=30)) as r:
                print(m, "->", r.status, (await r.text())[:300])
        calls = [
            ("setMyName", {"name": NAME}),
            ("setMyShortDescription", {"short_description": SHORT}),
            ("setMyDescription", {"description": DESC}),
        ]
        for m, data in calls:
            async with s.post(base + m, data=data,
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                print(m, "->", r.status, (await r.text())[:200])
        for m in ("getMyName", "getMyDescription", "getMyShortDescription"):
            async with s.get(base + m, timeout=aiohttp.ClientTimeout(total=30)) as r:
                print(m, "now:", r.status, (await r.text())[:300])

asyncio.run(main())