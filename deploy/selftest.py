# -*- coding: utf-8 -*-
"""Самотест контейнера: 4 сценария карточек без Telegram (FakeMsg).

Ссылки Яндекс/Авито берутся из cache.db, а если базы ещё нет (пре-тест до
переноса данных) — из известных живых URL.
"""
import asyncio
import io
import os
import sys
import types

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
import store  # noqa: E402

store.init_db()

YM_URL = ("https://market.yandex.ru/card/besprovodnyye-naushniki-apple-"
          "airpods-pro-3-anc-white-2025/245316212815699968")
AV_URL = ("https://www.avito.ru/moskva/audio_i_video/"
          "airpods_pro_2_garantiya_1_god_8197489761")


class FakeMsg:
    def __init__(self):
        self.sent = []
        self.photos = []
        self.from_user = types.SimpleNamespace(id=1)

    async def answer(self, text, **kw):
        self.sent.append(text)

    async def answer_photo(self, photo, caption=None, **kw):
        self.photos.append((photo, caption))


async def main():
    m = FakeMsg()
    await bot.scenario_item(m, 709476932)
    assert any("Цена" in s for s in m.sent), "wb card missing"
    print("WB OK, msgs:", len(m.sent), "photos:", len(m.photos))

    m = FakeMsg()
    await bot.scenario_ozon_item(m, 1835724801)
    assert any("Ozon" in s for s in m.sent), "ozon card missing"
    print("OZON OK, msgs:", len(m.sent), "photos:", len(m.photos))

    yurl = store.yandex_link_get("245316212815699968") or YM_URL
    m = FakeMsg()
    await bot.scenario_yandex_item(m, yurl)
    assert any("Яндекс" in s for s in m.sent), "yandex card missing"
    print("YANDEX OK, msgs:", len(m.sent), "photos:", len(m.photos))

    aurl = store.avito_link_get(8197489761) or AV_URL
    m = FakeMsg()
    await bot.scenario_avito_item(m, aurl)
    assert any("Авито" in s for s in m.sent), "avito card missing"
    print("AVITO OK, msgs:", len(m.sent), "photos:", len(m.photos))

    print("SELFTEST OK")


asyncio.run(main())
