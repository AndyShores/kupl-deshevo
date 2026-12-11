# -*- coding: utf-8 -*-
"""Проверка перенесённых данных: подписки, тарифы, кеш фото-хостов WB."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import store  # noqa: E402

store.init_db()
print("watches wb:", len(store.watch_list()))
print("watches ozon:", len(store.ozon_watch_list()))
print("watches avito:", len(store.avito_watch_list()))
print("photo host vol7094:", store.wb_photo_host_get(7094))
print("DB CHECK OK")
