# -*- coding: utf-8 -*-
"""Тестовый гейт автодеплоя низкорисковых фиксов (23.12.2026).

Запускается внутри контейнера kupl-bot на чистой копии кода из origin/main:
    docker run --rm -v /tmp/kupl-autodeploy:/app -w /app kupl-bot \
        python3 deploy/autotest.py

Гоняет офлайн-самотесты (без сети и без прод-БД) + eval/golden_check.py.
Исключены:
  * wave4C_selftest.py — печатает ИТОГ, но зависает на выходе (>90 с) в
    контейнере без Xvfb;
  * wave24_selftest.py — F3 (stale edge.pid) рассчитан на /proc хоста и в
    контейнере с чистым /app даёт ложный провал.
При провале — ненулевой Exit code и последние строки вывода в лог.
"""
import io
import os
import subprocess
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP = {"wave4C_selftest.py", "wave24_selftest.py"}
TIMEOUT_S = 120
# 24.12.2026: wave25 дергает LLM-цепочку (генерация заголовков поста) — на сервере
# под нагрузкой стабильно дольше 120 с; ставим ему собственный бюджет.
TIMEOUTS = {"wave25_selftest.py": 420}


def main() -> int:
    files = sorted(f for f in os.listdir(ROOT) if f.endswith("selftest.py"))
    files = [f for f in files if f not in SKIP]
    files.append(os.path.join("eval", "golden_check.py"))
    env = dict(os.environ, PYTHONIOENCODING="utf-8", TZ="Europe/Moscow")
    t0 = time.time()
    for rel in files:
        path = os.path.join(ROOT, rel)
        if not os.path.isfile(path):
            continue
        try:
            p = subprocess.run([sys.executable, rel], cwd=ROOT, env=env,
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=TIMEOUTS.get(rel, TIMEOUT_S))
        except subprocess.TimeoutExpired:
            print("FAIL %s timeout>%ss" % (rel, TIMEOUTS.get(rel, TIMEOUT_S)))
            return 1
        out = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()
        tail = out[-1][:200] if out else ""
        if p.returncode != 0:
            print("FAIL %s rc=%s %s" % (rel, p.returncode, tail))
            for ln in out[-8:]:
                print("    | " + ln[:220])
            return 1
        print("PASS %s :: %s" % (rel, tail))
    print("AUTOTEST OK tests=%d elapsed=%.1fs" % (len(files), time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
