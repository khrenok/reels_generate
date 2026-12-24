#!/bin/sh
# Entrypoint app-контейнера (Фаза 0): инициализация данных + запуск CMD.
#
# ru_stress.sqlite (~104 МБ, словарь русских ударений, ~2,9 млн слов) не входит
# в git (лимит GitHub 100 МБ). При первом старте скачивается по RU_STRESS_URL
# (GitHub Release-ассет или любое зеркало) прямо в каталог проекта — дальше
# живёт там и переживает пересоздание контейнеров. URL не задан/недоступен —
# ферма продолжает работать на STRESS_MAP/stress_map (см. VOICES_GUIDE.md).

set -e

if [ ! -f /app/ru_stress.sqlite ] && [ -n "$RU_STRESS_URL" ]; then
    echo "[entrypoint] ru_stress.sqlite не найден — скачиваю из RU_STRESS_URL ..."
    if curl -fSL --retry 3 --retry-delay 5 -o /app/ru_stress.sqlite.part "$RU_STRESS_URL"; then
        mv /app/ru_stress.sqlite.part /app/ru_stress.sqlite
        echo "[entrypoint] ru_stress.sqlite установлен."
    else
        rm -f /app/ru_stress.sqlite.part
        echo "[entrypoint] ВНИМАНИЕ: скачать ru_stress.sqlite не удалось —" \
             "авто-ударения работают только на STRESS_MAP/stress_map (VOICES_GUIDE.md)."
    fi
fi
if [ ! -f /app/ru_stress.sqlite ] && [ -z "$RU_STRESS_URL" ]; then
    echo "[entrypoint] ru_stress.sqlite не найден, RU_STRESS_URL не задан —" \
         "авто-ударения работают только на STRESS_MAP/stress_map (VOICES_GUIDE.md)."
fi

exec "$@"
