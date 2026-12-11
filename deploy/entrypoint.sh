#!/bin/sh
# Точка входа контейнера kupl: Xvfb → релей → токен-демон → бот.
# KUPL_NO_BOT=1 — поднять только инфраструктуру (для тестов/отладки).
set -e

Xvfb :99 -screen 0 1920x1080x24 >/dev/null 2>&1 &
sleep 2

python relay.py &
sleep 1
python token_daemon.py &
sleep 3

if [ "$KUPL_NO_BOT" = "1" ]; then
    echo "KUPL_NO_BOT=1: бот не запущен, контейнер жив для docker exec"
    exec sleep infinity
fi

exec python bot.py
