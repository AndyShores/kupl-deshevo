# -*- coding: utf-8 -*-
"""Служебная проверка TG-связи с нового хоста: отправить владельцу и удалить."""
import asyncio
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.aiohttp import AiohttpSession  # noqa: E402


async def main():
    session = AiohttpSession(proxy=config.SOCKS5_PROXY)
    # см. комментарий в bot.make_bot: rdns/IPv6 на туннеле виснут
    try:
        session._connector_init.update(rdns=False, family=socket.AF_INET)
    except AttributeError:
        pass
    bot = Bot(token=config.get_bot_token(), session=session)
    m = await bot.send_message(
        config.get_admin_ids()[0],
        "🚚 Служебная проверка: бот отвечает с нового сервера "
        "(сообщение удалится само).")
    await asyncio.sleep(4)
    await bot.delete_message(config.get_admin_ids()[0], m.message_id)
    await bot.session.close()
    print("TG PING OK", m.message_id)


asyncio.run(main())
