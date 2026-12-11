# -*- coding: utf-8 -*-
"""Ставит аватарку купл-боту через Bot API setUserProfilePhoto (aiohttp + SOCKS5)."""
import asyncio, glob, os, sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
import aiohttp
from aiohttp_socks import ProxyConnector

PROXY = "socks5://127.0.0.1:10808"
SECRETS = r"C:\Users\Andy\Documents\Проект по умолчанию\secrets\bots-tokens-2026-12.txt"
ASSETS = r"C:\Users\Andy\Documents\Проект по умолчанию\kupl-deshevo\assets"

tok = None
for line in open(SECRETS, encoding="utf-8"):
    if line.startswith("kupl_deshevo_bot"):
        tok = line.split(":", 1)[1].strip()
path = sorted(glob.glob(os.path.join(ASSETS, "avatar.*")))[0]
base = "https://api.telegram.org/bot%s/" % tok


async def main():
    conn = ProxyConnector.from_url(PROXY)
    async with aiohttp.ClientSession(connector=conn) as s:
        async with s.get(base + "getMe", timeout=aiohttp.ClientTimeout(total=30)) as r:
            me = await r.json()
            print("getMe:", r.status, str(me)[:120])
        data = aiohttp.FormData()
        data.add_field("photo", '{"type": "static", "photo": "attach://avatar"}')
        data.add_field("avatar", open(path, "rb"), filename="avatar.png",
                       content_type="image/png")
        async with s.post(base + "setMyProfilePhoto", data=data,
                          timeout=aiohttp.ClientTimeout(total=120)) as r:
            print("setMyProfilePhoto:", r.status, (await r.text())[:200])
        async with s.get(base + "getUserProfilePhotos",
                         params={"user_id": 9223593125, "limit": 3},
                         timeout=aiohttp.ClientTimeout(total=30)) as r:
            print("photos:", r.status, (await r.text())[:300])

asyncio.run(main())