# Docker-ферма (Фаза 0)

Обёртка без переписывания движков: веб-пульт (+ модули + агенты + редактор)
и движки живут в одном сервисе `app`, рядом поднимаются `comfyui` и `ollama`.
Разделение api/worker, очередь и БД — Фаза 1 (postgres/redis).

Движки запускаются контейнером точно так же, как локально:
сабпроцессами из пульта (карточки «Тест», «Прогон», кнопки ↻ в редакторе).

## Быстрый старт (машина без GPU, демо)

```bash
git clone https://github.com/khrenok/reels_generate.git
cd reels_generate
cp .env.example .env        # COMFY_PROFILES можно очистить — демо не требует GPU
docker compose up -d
# пульт/редактор: http://localhost:8020
```

В пульте включите демо-режим (кнопка в шапке или `docker compose run --rm app python run_webapp.py --mock`)
и нажмите «Запустить пайплайн»: цепь режиссёра пройдёт целиком, клипы/кадры/субтитры
нарисуются ffmpeg'ом — без Ollama/ComfyUI/TTS. Все файлы и API настоящие.

Сборка цели `base` (без torch) быстрее: `.env` -> `APP_BUILD_TARGET=base`, затем `docker compose build app`.
Для демо этого достаточно; при бое переключите обратно на `full`.

## Боевая ферма (GPU)

```bash
cp .env.example .env        # поправить GPU_DEVICE_ID/пути к моделям при желании
docker compose -f docker-compose.yml -f docker-compose.gpu.yml --profile gpu up -d
```

Поднимаются: `app` (GPU), `comfyui` (GPU), `ollama` (GPU). Требования:

- Linux: NVIDIA-драйвер + [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html);
- Windows: Docker Desktop с WSL2-бэкендом и включённым GPU (Settings -> Resources -> WSL Integration / GPU parity),
  плюс общий доступ к диску с каталогом проекта (Settings -> Resources -> File sharing).

Порядок первого боевого пуска:

1. `docker compose exec ollama ollama pull t-tech/T-pro-it-2.1:q4_K_M`
   (модель LLM из `.env`/`settings.json` — `paths.model`).
2. Модели ComfyUI: положить в `COMFYUI_MODELS_DIR` (или `docker-data/comfyui-models`):
   Flux (checkpoint), Wan 2.2 TI2V-5B, VAE, CLIP; LoRA персонажей — в `models/loras/`.
3. Workflows уже в репо: `workflows/workflow_api.json` (Wan I2V) и `workflows/image_workflow_api.json` (Flux)
   — свои экспорты просто перезаписывают эти файлы (контейнер видит их через bind).
4. Словарь ударений — см. следующий раздел.
5. В пульте выключить демо-режим -> «Запустить пайплайн».

QC сетей руками (если что-то молчит):

```bash
docker compose --profile gpu exec app curl -s http://comfyui:8188/system_stats | head -c 200
docker compose --profile gpu exec app curl -s http://ollama:11434/api/tags | head -c 200
```

## ru_stress.sqlite (словарь ударений, ~104 МБ)

Файл не входит в git (лимит GitHub 100 МБ). Без него озвучка работает на
`STRESS_MAP`/`stress_map`, но авто-ударения редких слов пропадают (VOICES_GUIDE.md).

Чтобы «чистая машина» не качала словарь руками:

1. Соберите локальный файл `ru_stress.sqlite` (из `series_pipeline_fixed.zip`).
2. Создайте в репо Release (например, `data-v1`) и загрузите файл как ассет.
3. Скопируйте URL ассета (правая кнопка на файле -> Copy link) в `.env`:
   `RU_STRESS_URL=https://github.com/khrenok/reels_generate/releases/download/data-v1/ru_stress.sqlite`
4. При первом старте entrypoint скачает файл в каталог проекта (bind-маунт хоста)
   и положит рядом с `generate_audio.py`. Дальше переживает пересоздание контейнеров.

Пока URL не задан — entrypoint просто честно предупреждает в логах `docker compose logs app`.

## Что где живёт (bind `./:/app`)

Репозиторий монтируется в контейнер целиком — рабочие данные остаются на хосте,
как при локальном запуске: `settings.json`, `story_bible.json` (+бэкапы в `backups/`),
`episodes/`, `output/epNNN/`, `voices/`, `workflows/`. Правки/артефакты видны
и контейнеру, и локальному `start.ps1` — пути не менялись.

Модели — по умолчанию в `docker-data/` внутри клона (чистая машина);
`COMFYUI_MODELS_DIR`/`OLLAMA_MODELS_DIR` в `.env` подключают готовые каталоги хоста.

## Отдельные контуры и тесты в контейнере

```bash
# один движок (как в README, но в контейнере):
docker compose run --rm app python generate_audio.py \
    --episode episodes/ep001.json --bible story_bible.json --timing-only --out output/ep001

# смок-тесты каркаса и редактора (как в CI):
docker compose run --rm app python tests/smoke_test.py
docker compose run --rm app python tests/editor_smoke_test.py

# справка движка:
docker compose run --rm app python generate_video.py --help
```

`start.ps1` остаётся рабочим локальным способом запуска (машина без docker);
docker и локальный запуск пользуются одними и теми же файлами проекта.

## Переменные .env

| Переменная | Дефолт | Смысл |
|---|---|---|
| `COMPOSE_PROFILES` | `gpu` | `gpu` = поднимать comfyui+ollama; пусто = только app (демо) |
| `APP_BUILD_TARGET` | `full` | `full` = torch cu128+Chatterbox; `base` = пульт/мок без torch |
| `GPU_DEVICE_ID` | `0` | индекс карты (nvidia-smi) для оверлея GPU |
| `VRAM_OVERRIDE_GB` | `16` | подсказка профиля VRAM (rtx5080); реестр моделей — Фаза 3 |
| `COMFY_URL` | `http://comfyui:8188` | читает generate_video.py (микро-патч Фазы 0) |
| `OLLAMA_HOST` | `http://ollama:11434` | читает пакет ollama (generate_episode.py) |
| `APP_PORT` / `COMFYUI_PORT` / `OLLAMA_PORT` | 8020/8188/11434 | порты на хосте |
| `COMFYUI_MODELS_DIR` | `./docker-data/comfyui-models` | bind каталога моделей или пусто |
| `OLLAMA_MODELS_DIR` | `./docker-data/ollama` | bind хранилища Ollama или пусто |
| `RU_STRESS_URL` | — | URL словаря ударений для entrypoint |

## CI

`.github/workflows/ci.yml`: на каждый push/PR — смок-тесты (25+80) без GPU:
`pip install -r docker/requirements-app.txt` + ffmpeg + `tests/*_smoke_test.py`.

## Ограничения Фазы 0 (честно)

- Один сервис `app` = пульт+движки: очередь/параллельность/восстановление после
  `kill -9` — Фаза 1 (postgres/redis + разделение api/worker).
- Идемпотентного реестра моделей и профилей GPU ещё нет (Фаза 3): `VRAM_OVERRIDE_GB`
  пока информационный, concurrency=1.
- ComfyUI-образ без кастомных нод (GGUF/A14B, latentsync, mmaudio) — Фаза 3;
  штатный Wan 2.2 TI2V-5B (родная нода Wan22ImageToVideoLatent) работает.
- ComfyUI GPU+16 ГБ: одновременно с Flux/Chatterbox могут не влезть — выгружайте
  Ollama (кнопка/лог пульта это уже делает, как и start.ps1).
