# tts.Dockerfile — контур озвучки (фаза 0, профиль extras).
# Движки репо: Silero v5 (torch.hub, фиксированные голоса) и Chatterbox
# Multilingual V3 (клонирование тембра по reference-записи, см.
# docs/VOICES_GUIDE.md). Сборка CPU-torch; GPU-вариант — фаза 3 (TTSProvider):
#   --index-url https://download.pytorch.org/whl/cu124 + nvidia runtime.
#
# Код движков монтируется с хоста (.:/app) — образ только с зависимостями.
# ru_stress.sqlite (~104 МБ) в git не входит: положить в корень репо
# (см. README) — он попадёт в контейнер вместе с монтированием.
#
# Сборка:  docker compose --profile extras build tts   (образ ~2-3 ГБ: torch)

FROM python:3.11-slim

WORKDIR /app

# CPU-torch (для GPU замените index-url) + зависимости движка озвучки:
RUN pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu \
        torch torchaudio \
    && pip install --no-cache-dir \
        soundfile \
        omegaconf \
        chatterbox-tts

# Сервис-скелет фазы 0: реальную работу (синтез реплик, кэш wav) начнёт
# выполнять TTSProvider фазы 3; команда подменяется в docker-compose.yml.
CMD ["python", "-c", "print('tts: скелет фазы 0 (profile extras) — активация в фазе 3')"]
