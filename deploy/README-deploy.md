# Деплой бэкенда «Купи дешевле» на srv (192.168.1.74)

Перенос с Windows-хоста владельца 12.12.2026: весь стек (bot.py + relay.py +
token_daemon.py) живёт в одном Docker-контейнере на домашнем GPU-сервере.
Причины переноса: сервер всегда онлайн, Telegram с RU-егресса закрыт RKN —
на srv поднят SOCKS-туннель до нероссийского VPS (systemd `kupl-tg-socks`),
LLM gptoss20b становится localhost:8081, внешний IP тот же домашний
(188.244.38.4) — репутация у антиботов Ozon/Авито сохраняется.

## Компоненты на srv

- `/opt/kupl` — рабочая копия репозитория (bind-mount в контейнер как /app):
  код, `edge-profile` (куки WB для токен-демона), `cache.db` (подписки,
  история цен, тарифы), `.env`, `secrets/wb-cookies.txt`, логи.
- systemd `kupl-tg-socks` — SSH SOCKS-туннель `127.0.0.1:10808` до DE-VPS
  (ключ `id_nuxt_german`): только для Telegram API, бот ходит через него
  штатным `SOCKS5_PROXY` из config.py.
- systemd `kupl-docker` — контейнер `kupl-bot` (`--network host`):
  entrypoint поднимает Xvfb :99, relay.py, token_daemon.py, затем bot.py.
  Релей и демон пишут свои логи в /app (файлы relay.log/token_daemon.log).
- Браузер в контейнере — Debian chromium (`EDGE_EXE=/usr/bin/chromium`
  в .env), «headed» под Xvfb; убивание зависшего браузера на Linux —
  `pkill -f edge-relay-profile` (ветка os.name != nt в relay/token_daemon).

## Эксплуатация

- Статус: `systemctl status kupl-docker kupl-tg-socks`
- Логи бота: `docker exec kupl-bot tail -n 50 /app/bot.log`
  (или journalctl -u kupl-docker)
- Релей: `curl -s 127.0.0.1:9077/healthz`
- Обновление кода: `cd /opt/kupl && git pull` (или rsync с дев-машины),
  затем `docker build -t kupl-bot -f deploy/Dockerfile /opt/kupl`
  и `systemctl restart kupl-docker`.
- Пересборка образа: та же команда build; данные в /opt/kupl не теряются.
- KUPL_NO_BOT=1 (`docker run -e KUPL_NO_BOT=1 …`) — поднять только Xvfb +
  релей + демон для отладки без второго поллинга Telegram (двойной поллинг
  одним токеном даёт конфликт 409).

## Автодеплой низкорисковых фиксов (23.12.2026)

Владелец разрешил автодеплой низкорисковых фиксов из отзывов после зелёных
тестов. Механика на srv:

- `systemd` `kupl-autodeploy.timer` (каждые 5 минут) запускает
  `/opt/kupl/deploy/autodeploy.sh`.
- Деплоятся только коммиты, у которых КАЖДЫЙ новый заголовок помечен
  `[autodeploy]` (например: `fix(ux): [autodeploy] ...`), и только если среди
  изменённых файлов нет защищённых: `deploy/`, `.env*`, `config.py`,
  `webadmin.py`, `store.py`, `tbank_api.py`, `pay_email_selftest.py`,
  `token_daemon.py`, `relay.py`.
- Перед деплоем на чистой копии `origin/main` запускается `deploy/autotest.py`
  в контейнере `kupl-bot` (офлайн-самотесты + `eval/golden_check.py`, ~100 с;
  исключены зависающая wave4C и зависящая от /proc хоста wave24).
- После `systemctl restart kupl-docker` проверяются `/health` = ok и Up;
  при провале — автоматический откат на предыдущий HEAD.
- Журнал: `/var/log/kupl-autodeploy.log`.

## Чего не переносили

- edge-relay-profile (853 МБ) — создан заново: сессии релея анонимные,
  куки/челленджи Ozon и Авито прогреваются сами за первые запросы.
- zvonki-check — отдельный бот, остался на Windows-хосте до решения владельца.
