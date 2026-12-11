# Бэкенд «Купи дешевле» на сервере srv (192.168.1.74): один контейнер со
# всем стеком (бот + браузерный релей + токен-демон WB). Chromium в контейнере
# работает «headed» под Xvfb — антиботы Ozon/Авито/Яндекса принимают живой
# браузерный контекст, headless не проверяли (не рискуем).
FROM python:3.12-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium xvfb fonts-liberation fonts-dejavu-core \
        procps curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN chmod +x deploy/entrypoint.sh

# виртуальный экран для chromium
ENV DISPLAY=:99

CMD ["./deploy/entrypoint.sh"]
