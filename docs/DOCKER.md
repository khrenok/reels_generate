# Docker-стек оркестрации — фаза 0

Ветка `feature/orchestrator`. Фаза 0 **контейнеризует инфраструктуру**, не трогая
существующий пайплайн: ни один файл движков/пульта не изменён, `start.ps1`
работает как раньше. Детали текущей архитектуры — `docs/ARCHITECTURE.md`,
состояние репозитория перед рефакторингом — `PROJECT_MAP` (сессия рефакторинга).

## Принцип совместимости фазы 0

Движки на хосте (`generate_video.py`) обращаются к ComfyUI на
`127.0.0.1:8188` (захардкожено), Ollama-клиент — на `127.0.0.1:11434`.
Поэтому контейнеры **публикуют те же порты на хост** — после
`docker compose up -d` контейнерные ComfyUI/Ollama заменяют локальные
приложения без единой правки кода. Перенос исполнения движков в worker-контейнеры
— фаза 1 (потребует однострочный env-override `COMFY` в `generate_video.py`).

## Быстрый старт

```bash
python scripts/init_volumes.py      # тома + .env + проверки docker/GPU
docker compose up -d                # инфраструктура (default-профиль)
docker compose exec ollama ollama pull t-tech/T-pro-it-2.1:q4_K_M
docker compose --profile app up -d --build   # пульт в контейнере: http://127.0.0.1:8020
```

Существующие модели можно не перекачивать: укажите в `.env` реальные папки
(`COMFYUI_MODELS_DIR=C:/ComfyUI/models`, `OLLAMA_MODELS_DIR` на вашу
`~/.ollama`) — контейнеры подхватят их биндом.

## Профили

| Профиль | Сервисы | Статус фазы 0 |
|---|---|---|
| *(без профиля)* | redis, postgres, ollama, comfyui | рабочая инфраструктура |
| `app` | api | веб-пульт в контейнере, демо-режим (`--mock`): движки в контейнере пока не достучатся до ComfyUI (захардкоженный адрес — фаза 1) |
| `worker` | worker | скелет: образ + монтирование репо; legacy-движки и репликация worker-gpu-N — фаза 1 |
| `extras` | tts, train | скелеты: tts (Dockerfile с Silero/Chatterbox) и train (kohya+LTX-2) — фазы 3-4 |

## Переменные `.env`

| Переменная | Дефолт | Смысл |
|---|---|---|
| `COMFYUI_IMAGE` | `ghcr.io/comfy-org/comfyui:latest` | образ ComfyUI (своя сборка — переопределите) |
| `COMFYUI_PORT` | `8188` | порт на хосте — как в `generate_video.py` |
| `COMFYUI_MODELS_DIR` | `./volumes/comfyui/models` | папка моделей (бинд; можно существующую) |
| `OLLAMA_PORT` | `11434` | порт на хосте |
| `OLLAMA_MODELS_DIR` | `./volumes/ollama` | папка моделей Ollama (бинд) |
| `OLLAMA_LLM_MODEL` | `t-tech/T-pro-it-2.1:q4_K_M` | модель для pull-подсказки |
| `POSTGRES_USER/PASSWORD/DB` | `reels` | инстанс для оркестратора (фаза 1+) |
| `API_PORT` | `8020` | порт пульта |
| `GPU_COUNT` | `1` | для репликации worker-ов (фаза 1) |

## Тома

```
volumes/
├── comfyui/{models/{diffusion_models,loras,vae,text_encoders,clip_vision,
│   upscale_models,controlnet},output,user}   # бинд-маунт ComfyUI
├── ollama/                                   # бинд-маунт Ollama
└── shared/{workflows,story_bible.json,voices,episodes,music,outputs,backups}
                                             # общий слой артефактов (фаза 1+:
                                             # orchestrator, шаринг между сервисами)
```

`redis_data` / `pg_data` — именованные тома compose. `volumes/` и `.env`
добавлены в `.gitignore` — модели и локальные пути в git не попадают.

## GPU

Для ComfyUI/Ollama на карте нужен NVIDIA Container Toolkit; в
`docker-compose.yml` у сервисов `ollama`/`comfyui` готовые закомментированные
блоки `deploy.resources.reservations.devices` — раскомментируйте и
`docker compose up -d --force-recreate`. Проверка после старта:

```bash
docker compose exec comfyui nvidia-smi
docker compose exec ollama ollama run t-tech/T-pro-it-2.1:q4_K_M "привет"   # должен ответить не мгновенно
```

## Что фаза 0 НЕ делает (намеренно)

* код оркестратора ещё не пишется — Redis/Postgres подняты как инфраструктура
  для фазы 1 (очереди, идемпотентность, статус-модель);
* движки не исполняются в контейнерах (api-контейнер — демо-режим);
* сетевые имена (`comfyui`, `ollama`) движки пока не используют — до env-override фазы 1.

## Диагностика

```bash
docker compose ps                     # состояние (с профилями: --profile app и т.д.)
docker compose logs -f comfyui         # логи ComfyUI
docker compose exec ollama ollama list # скачанные модели
curl http://127.0.0.1:8188/            # ComfyUI жив (движок видео ходит сюда же)
docker compose down                    # остановить (тома живут)
docker compose down -v                 # ОСТОРОЖНО: сносит redis_data/pg_data
                                      # (модели в биндах volumes/ не трогает)
```

## Дорожная карта оркестрации

| Фаза | Содержимое |
|---|---|
| 0 (эта) | compose-стек + тома + env-совместимость портов |
| 1 | orchestrator-core: DAG-прогоны, Redis-очередь + sha256-идемпотентность, worker-контейнеры с legacy-движками (env-override COMFY), WS-события |
| 2 | Pydantic-контракты, `models.yaml` capability, Provider-абстракции (RenderProvider: comfyui \| legacy_engine) |
| 3 | TTSProvider (GPT-SoVITS-альтернатива), MMAudio lipsync/SFX + ducking, форматы/варианты |
| 4 | train (kohya+LTX-2) + LoRA-фабрика + Asset Manager |
| 5 | мульти-GPU планирование по VRAM-capability |
| 6 | финальная миграция путей артефактов (`outputs/{series_id}/ep{NNN}/{variant_id}/…`) |

Красная линия каждой фазы: существующий (хостовой) путь запуска остаётся рабочим.
