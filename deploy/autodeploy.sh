#!/bin/bash
# Автодеплой низкорисковых фиксов «Купи дешевле» (23.12.2026, разрешено владельцем).
# Запускается systemd-таймером kupl-autodeploy.timer на srv (192.168.1.74).
#
# Условия деплоя (все обязательны):
#   1. в origin/main появились новые коммиты;
#   2. КАЖДЫЙ новый коммит помечен [autodeploy] в заголовке;
#   3. среди изменённых файлов нет защищённых (deploy/, .env*, безопасность,
#      платежи, авторизация, БД-схема, токен-демон/WB-сессия);
#   4. офлайн-самотесты на чистой копии origin/main зелёные (deploy/autotest.py);
#   5. после рестарта /health отвечает ok и контейнер Up;
#      иначе — автоматический откат на предыдущий HEAD.
# Итог каждого шага — в /var/log/kupl-autodeploy.log.
set -u
REPO=/opt/kupl
LOG=/var/log/kupl-autodeploy.log
LOCK=/run/kupl-autodeploy.lock
TMP=/tmp/kupl-autodeploy
OUT=/tmp/kupl-autotest.out
export GIT_SSH_COMMAND="ssh -i /root/.ssh/id_ed25519 -o IdentitiesOnly=yes"

exec 9>"$LOCK" || exit 0
flock -n 9 || exit 0

log() { echo "$(date '+%F %T') $*" >> "$LOG"; }

cd "$REPO" || exit 1
git fetch -q origin >> "$LOG" 2>&1 || { log "fetch failed"; exit 0; }
CUR=$(git rev-parse HEAD)
NEW=$(git rev-parse origin/main)
[ "$CUR" = "$NEW" ] && exit 0

# 2. все новые коммиты помечены [autodeploy]
if git log "$CUR..$NEW" --format=%s | grep -vq '\[autodeploy\]'; then
  log "skip $NEW: not [autodeploy]"
  exit 0
fi

# 3. защищённые пути
if git diff --name-only "$CUR..$NEW" | grep -Eq '(^deploy/|(^|/)\.env|(^|/)config\.py$|tbank_api\.py$|pay_email_selftest\.py$|webadmin\.py$|store\.py$|token_daemon\.py$|relay\.py$)'; then
  log "skip $NEW: protected paths ($(git diff --name-only "$CUR..$NEW" | tr '\n' ' '))"
  exit 0
fi

# 4. тестовый гейт на чистой копии
rm -rf "$TMP" && mkdir -p "$TMP"
git archive "$NEW" | tar -x -C "$TMP"
if ! timeout 600 docker run --rm -v "$TMP:/app" -w /app kupl-bot \
        python3 deploy/autotest.py > "$OUT" 2>&1; then
  log "tests FAILED $NEW: $(tail -1 "$OUT" 2>/dev/null)"
  exit 0
fi
log "tests OK $NEW ($(tail -1 "$OUT")) -> deploy (prev=$CUR)"

# 5. деплой + смок + откат
git reset --hard "$NEW" >> "$LOG" 2>&1
systemctl restart kupl-docker >> "$LOG" 2>&1
sleep 30
HEALTH=$(curl -s -m 10 http://127.0.0.1:8099/health 2>/dev/null)
UP=$(docker ps --filter name=kupl-bot --format '{{.Status}}' | head -1)
if echo "$HEALTH" | grep -q '"ok": true' && echo "$UP" | grep -q '^Up'; then
  log "DEPLOYED OK $NEW health_ok container=[$UP]"
else
  log "smoke FAILED $NEW (health=${HEALTH:0:80} container=[$UP]) -> rollback to $CUR"
  git reset --hard "$CUR" >> "$LOG" 2>&1
  systemctl restart kupl-docker >> "$LOG" 2>&1
  sleep 20
  log "ROLLED BACK to $CUR health=$(curl -s -m 10 http://127.0.0.1:8099/health 2>/dev/null | head -c 80)"
fi
exit 0
