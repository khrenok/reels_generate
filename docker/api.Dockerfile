# api.Dockerfile — веб-пульт reels_generate (run_webapp.py) в контейнере.
# Фаза 0: образ несёт ТОЛЬКО зависимости пульта/лёгких модулей — код
# монтируется с хоста (volumes: .:/app в docker-compose.yml), поэтому правки
# репо не требуют пересборки. settings.json (локальное состояние пульта) —
# тоже с хоста, одна копия состояния на ферму.
#
# Сборка:  docker compose --profile app up -d --build

FROM python:3.11-slim

WORKDIR /app

# Пульт:        fastapi + uvicorn
# Модули (лёгкая часть без torch): ollama (клиент), pydantic (сценарный движок),
# requests + pillow (кадровая часть видео-движка, мульти-LoRA маски).
# Тяжёлые зависимости (torch для TTS) в контейнере api НЕ ставятся —
# доступность честно проверяется карточками модулей (availability()).
RUN pip install --no-cache-dir \
        "fastapi" \
        "uvicorn[standard]" \
        "pydantic>=2" \
        "requests" \
        "pillow" \
        "ollama"

EXPOSE 8020

# Порт и хост задаёт docker-compose (command: run_webapp.py --host 0.0.0.0).
CMD ["python", "run_webapp.py", "--host", "0.0.0.0", "--port", "8020"]
