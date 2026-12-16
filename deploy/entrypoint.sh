#!/bin/sh
# Точка входа контейнера kupl: Xvfb → релей → токен-демон → бот.
# KUPL_NO_BOT=1 — поднять только инфраструктуру (для тестов/отладки).
set -e

# Российский корневой УЦ Минцифры (Russian Trusted Root CA): цепочку
# securepay.tinkoff.ru выпускает Russian Trusted Sub CA, которого нет в
# ca-certificates Debian — без установки корня Init Т-Банка падал
# CERTIFICATE_VERIFY_FAILED (12.12.2026). Ставим при каждом старте, чтобы
# переживать пересборки образа.
if [ -f /app/deploy/ru-trusted-root-ca.crt ]; then
    cp /app/deploy/ru-trusted-root-ca.crt \
       /usr/local/share/ca-certificates/ru-trusted-root-ca.crt
    update-ca-certificates >/dev/null 2>&1 || true
fi

# Stale X-замок после `docker restart` (тот же /tmp): Xvfb тогда молча не стартует
# и релей не находит CDP. Чистим перед стартом (ещё никто не слушает :99).
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true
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
