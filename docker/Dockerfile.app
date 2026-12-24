# syntax=docker/dockerfile:1
# Образ app (Фаза 0): веб-пульт + движки reels_generate в ОДНОМ сервисе.
# Разделение api/worker придёт с очередью (Фаза 1, postgres/redis).
#
# Цели сборки (выбор — .env -> APP_BUILD_TARGET, см. docker-compose.yml):
#   base — пульт/мок/редактор без torch: чистая машина, быстрый старт и CI;
#   full — боевая ферма: torch cu128 (Blackwell, sm_120) + Chatterbox + движки.
#
# Сборка:  docker compose build app

FROM python:3.12-slim AS base

# системные зависимости: ffmpeg/ffprobe (склейки, субтитры, QC, мок-рендер),
# curl (healthcheck пульта); git не нужен — код приходит через COPY/bind
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# лёгкие python-зависимости пульта/мока (тяжёлые — в цели full ниже);
# список переиспользуется CI:  pip install -r docker/requirements-app.txt
COPY docker/requirements-app.txt /tmp/requirements-app.txt
RUN pip install --no-cache-dir -r /tmp/requirements-app.txt

# код проекта; в бою каталог перекрыт bind-маунтом ./ (docker-compose.yml),
# чтобы settings.json, episodes/, output/, backups/, voices/, workflows/
# жили на хосте — как при локальном запуске мимо docker
COPY . /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8

# entrypoint: инициализация ru_stress.sqlite (RU_STRESS_URL) + запуск CMD
COPY docker/entrypoint-app.sh /entrypoint-app.sh
RUN chmod +x /entrypoint-app.sh
ENTRYPOINT ["/entrypoint-app.sh"]

# пульт: http://0.0.0.0:8020 (run_webapp.py умеет --host/--port)
CMD ["python", "run_webapp.py", "--host", "0.0.0.0", "--port", "8020"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -fsS http://localhost:8020/api/state >/dev/null || exit 1

# ---------------------------------------------------------------------
FROM base AS full

# torch под Blackwell (RTX 50xx, sm_120): только cu128, иначе «no kernel image
# is available» (см. LORA_GUIDE.md). На машинах без GPU этот же torch работает CPU.
RUN pip install --no-cache-dir torch torchaudio --index-url https://download.pytorch.org/whl/cu128

# TTS: Silero хватает torch; Chatterbox — клонированные голоса (VOICES_GUIDE.md).
# setuptools<81: в >=82 удалён pkg_resources, от него зависит водяной знак
# resemble-perth — без отката Chatterbox молча уходит на Silero.
RUN pip install --no-cache-dir "setuptools<81" chatterbox-tts soundfile omegaconf
