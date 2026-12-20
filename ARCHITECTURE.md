# Архитектура модульного пайплайна

Этот документ описывает рефакторинг из ветки `feature/modular-pipeline`:
пайплайн разбит на независимо активируемые модули, добавлены агенты
**Режиссёр** и **Монтажёр**, управлять всем можно из веб-пульта.

## Зачем

Ветка `fix/static-frames-and-sync` превратила три движка
(`generate_episode.py` 462 строк, `generate_audio.py` 1018,
`generate_video.py` 1615) в зрелые, но МОНОЛИТНЫЕ блоки. Ферма `start.ps1`
гоняет их цепочкой — но:

* пощупать один контур (например, только кадры LoRA) можно только
  руками собирая команду из README;
* что происходит внутри ночного прогона — видно только в терминале;
* лимит серии, порядок шагов и решения («пропустить длинный эпизод»)
  зашиты в PowerShell, который не отладить и не расширить.

Принцип рефакторинга: **движки не переписываются**. Весь боевой код
(Ollama-сценарии с валидатором, ударения, Chatterbox-фоллбеки,
мульти-LoRA inpaint, I2V-сшивка, кэш по хешам) остаётся в
`generate_*.py` и вызывается модулями как сабпроцесс/библиотека.
Новый слой — только каркас, оркестрация и интерфейс.

## Слой pipeline/

```
pipeline/
├── config.py      settings.json (ВКЛ/ВЫКЛ модулей, аргументы, лимиты)
│                  + ModuleContext: пути эпизода, bible, timing
├── events.py      EventBus: логи/статусы/решения агентов -> пульт
├── runner.py      один прогон за раз; остановка; история прогонов
├── modules/
│   ├── base.py    BaseModule: availability()/enabled()/run(ctx)
│   ├── script_module.py    Сценарий     (движок generate_episode.py)
│   ├── dialogue_module.py  Реплики      (свой LLM-контур + shorten)
│   ├── audio_module.py     Звук         (generate_audio.py --timing-only)
│   ├── image_module.py     Картинки LoRA (кадры из generate_video.py)
│   └── video_module.py     Видео        (generate_video.py целиком)
└── agents/
    ├── director.py   Режиссёр: цепь, контроль хронометража, решения
    └── editor.py     Монтажёр: финальная сборка + QC
```

### Контракт модуля

```python
class BaseModule:
    id: str; title: str; kind: str        # module | agent
    order: int                            # позиция в цепи режиссёра
    def availability(self) -> (bool, str) # зависимости НЕ импортируя torch
    def enabled(self) -> bool             # галочка из settings.json
    def run(self, ctx: ModuleContext, **overrides) -> ModuleResult
```

* `availability()` проверяет пакеты через `find_spec` без импорта — пульт
  открывается за секунду даже без GPU-окружения и честно пишет, чего не хватает;
* логи движков транслируются построчно в шину (`BaseModule._run_py`);
* мок-режим (`pipeline.mock`) имитирует движки и рисует артефакты-заглушки —
  вся цепь гоняется без Ollama/ComfyUI/TTS (демо и smoke-тест).

### Что делает каждый модуль

| Модуль | Артефакты | Особенности |
|---|---|---|
| **script** | `episodes/epNNN.json` + `.md` | обёртка контура 1; после прогона сверяет фактический номер файла |
| **dialogue** | перезаписывает `epNNN.json` | НОВЫЙ код: реплики по сценам через Ollama (схемы из движка), валидатор имён/длины/эмоций; режим `shorten` — сжатие под бюджет секунд |
| **audio** | `output/epNNN/timing.json`, `audio/*.wav` | режим `--timing-only` движка; итог против лимита в сообщении |
| **image** | `output/epNNN/frames/*.png` | импортирует кадровую часть `generate_video.py` как библиотеку; та же раскадровка шотов → ключи кэша СОВПАДАЮТ с видео-контуром |
| **video** | `output/epNNN/episode_NNN_final.mp4` | полный прогон движка; кадры из кэша модуля image подхватываются |
| **director** | решения | см. ниже |
| **editor** | `episode_NNN_voiced.mp4` + `.srt` | финальное наложение (`generate_audio.py --video`), вжигание субтитров, QC через ffprobe |

### Режиссёр

Логика start.ps1, перенесённая в Python + решения:

1. нет `epNNN.json` → модуль **script**;
2. включён контур реплик → **dialogue** (polish);
3. **audio** (замер) — обязателен;
4. `timing.json.total_seconds` против лимита (`pipeline.max_episode_seconds`, дефолт 190):
   перелимит → просит **dialogue** сделать `shorten` → перемер → всё ещё длинно
   → эпизод пропущен (как `-AllowLongEpisodes` не задан в start.ps1);
   `allow_long=true` — продолжаем вопреки;
5. включён **image** — прогрев кэша кадров;
6. **video** — финальный mp4 (если уже есть — пропускает);
7. **editor** — voiced-ролик, субтитры, QC.

Все решения — события `kind="decision"` (в консоли жёлтые): «озвучка 214 c
> лимита — прошу сжать диалоги», «хронометраж 148 c — в лимите»...

### Монтажёр

Финальная сборка + контроль качества: длительность voiced против timing
(ffprobe), наличие `.srt`, предупреждение при расхождении > 3 c.

## Веб-пульт (`webapp/`)

```
python run_webapp.py            # http://127.0.0.1:8020
python run_webapp.py --mock     # включить демо-режим и открыть
```

Зависимости пульта: `pip install fastapi "uvicorn[standard]"` — и ВСЁ:
torch/ollama/chatterbox не нужны до реальных прогонов.

| endpoint | действие |
|---|---|
| `GET /api/state` | модули (статус, доступность, включённость), прогон, эпизоды |
| `POST /api/modules/{id}/toggle` | включить/выключить модуль в цепи |
| `POST /api/modules/{id}/run` | одиночный «Тест» модуля (эпизод по номеру) |
| `POST /api/pipeline/start` | полный прогон цепи (режиссёр) |
| `POST /api/pipeline/stop` | остановить прогон (убивает сабпроцесс движка) |
| `GET/POST /api/settings` | settings.json целиком (JSON-редактор) |
| `GET/POST /api/bible` | story_bible.json (с бэкапом в backups/) |
| `GET /api/episodes` | список эпизодов + флаги Т/V/З |
| `GET /api/logs` | кольцевой буфер событий |
| `WS /ws` | живой поток событий в консоль пульта |

Интерфейс: карточки 5 модулей + 2 агентов (переключатель «в цепи», кнопка
«Тест», статус, причина недоступности), панель «Прогон» (номер эпизода,
«новый эпизод», Запустить/Остановить), список эпизодов с готовностью,
живая консоль (логи движков / статусы / решения режиссёра), редакторы
настроек и библии. Автообновление состояния — каждые 3 c + WebSocket.

## Монтажный редактор (`webapp/editor.py` + `webapp/script_import.py`)

Второй экран пульта (`/editor`) — работа с эпизодом сцена-за-сценой:

| endpoint | действие |
|---|---|
| `POST /api/editor/import` | импорт сценария (текст/JSON) → `episodes/epNNN.json`; сцены и реплики разбираются парсером `script_import.py` (заголовки «СЦЕНА 1. ЛОКАЦИЯ. ВРЕМЯ», реплики «ИМЯ (эмоция): текст»; чужой ep-JSON валидируется) |
| `GET /api/editor/episodes/{n}` | монтажный стол: сцены + тайминги + клипы + шоты + план `shot_plan.json` |
| `POST /api/editor/episodes/{n}/scenes/{k}` | правка одной сцены (диалоги, локация, action) — бэкап в `backups/` |
| `POST /api/editor/episodes/{n}/shot-plan` | план шотов сцены; `timing_core.normalize_custom_shots` сводит сумму кадров к контракту (сумма = чанкам сцены), число шотов подгоняется кратностью 4n+1 |
| `POST /api/editor/episodes/{n}/regen` | перегенерация ОТДЕЛЬНОЙ сцены: `video` (движок с `--scenes N`), `image`, `audio` или `dialogue` |
| `POST /api/editor/episodes/{n}/assemble` | пересборка финала из готовых клипов сцен (ffmpeg concat) + voiced монтажёром |
| `GET /api/editor/media/{path}` | раздача mp4/png/wav/srt с поддержкой Range для плеера; только из-под корня проекта и только перечисленные типы |

Артефакты редактора — те же файлы движка: `clips/scene_NN.mp4` (сцена),
`clips/scene_NN_sII.mp4` (шот), `frames/*.png` (превью). Ключевая деталь:
`video_module` автоматически подхватывает `output/epNNN/shot_plan.json`
и передаёт движку как `--shot-plan` — generate_video.py строит раскадровку
по пользовательскому плану вместо автораскадровки.

В мок-режиме посценный рендер настоящий по файлам: video_module рисует
ffmpeg'ом цветные клипы сцены/шотов (длины — по timing.json) и склеивает
финал, монтажёр копирует voiced и пишет .srt из timing — редактору есть что
показать без ComfyUI/TTS.

## Как добавить свой модуль

1. создать `pipeline/modules/my_module.py`:

   ```python
   class MyModule(BaseModule):
       id = "my"; title = "Мой модуль"; order = 35
       def availability(self):  # вернуть (True, "") или (False, "причина")
       def run(self, ctx, **kw) -> ModuleResult:
           code = self._run_py(ctx, "my_engine.py", ["--episode", str(ctx.episode_path)])
           ...
   ```

2. добавить класс в `MODULE_CLASSES` в `pipeline/modules/__init__.py`;
3. при желании — блок в `DEFAULT_SETTINGS["modules"]` (аргументы по умолчанию);
4. карточка в пульте, toggle и «Тест» появятся сами.

## Тестирование

* `python tests/smoke_test.py` — 21 проверка без движков: реестр, конфиг,
  шина, одиночный прогон, полная цепь режиссёра в мок-режиме, остановка;
* `python tests/editor_smoke_test.py` — 30 проверок монтажного редактора:
  импорт сценария, стол, план шотов (контракт сумм), посценный mock-рендер
  mp4, правка диалогов, сборка финала, media с Range, защита раздачи от
  выхода за корень проекта, настоящие PNG-превью в мок-режиме;
* демо-режим (`--mock`) — тот же прогон, но вживую в пульте и редакторе;
* каждый модуль — «Тест» на карточке: только его контур, только его эпизод.

## Что осталось совместимым

* `start.ps1` работает как раньше — движки и пути не менялись;
* `timing_core.py` остаётся единой математикой длительностей;
* `settings.json` создается автоматически из дефолтов, `.gitignore` расширен
  (`settings.json` — локальное состояние пульта).
