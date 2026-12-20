# reels_generate — автогенерация ИИ-сериалов в формате Reels

Пайплайн производит вертикальные мини-серии (2–3 минуты на эпизод) целиком на
локальной ферме: сценарий → стартовые кадры Flux → анимация Wan 2.2 TI2V-5B →
озвучка Silero/Chatterbox → субтитры → финальный монтаж. Рассчитан на
RTX 5080 16 ГБ + ComfyUI, но подойдёт любой карте с 16 ГБ VRAM.

## Состав контуров

| Файл | Контур | Что делает |
|---|---|---|
| `generate_episode.py` | 1. Сценарий | Серии (JSON + .md) через локальную Ollama по `story_bible.json`; валидатор имён/бюджета слов/длины реплик, continuity-дайджест в bible |
| `generate_video.py` | 2. Видео | Стартовые кадры Flux (LoRA-персонажи, мульти-LoRA inpaint) → I2V Wan 2.2 TI2V-5B через ComfyUI API → валидация каждого клипа (ffprobe + freezedetect) → склейка ffmpeg |
| `generate_audio.py` | 2.5 Озвучка | Silero (фикс. голоса) или Chatterbox (клонирование тембра); тайминги в `timing.json` для контура 2; субтитры .srt; наложение на видео |
| `timing_core.py` | — | Единая математика длительностей для контуров 2 и 2.5: сцены 2–3 мин формата делятся на чанки/шоты 49–241 кадр (4n+1) |
| `start.ps1` | Ферма | Оркестратор ночного прогона всех эпизодов: preflight (ComfyUI, ffmpeg/ffprobe, словарь ударений) → сценарии → озвучка-замер → контроль длины → видео → звук+субтитры |
| `voices_check.py` | — | A/B/C-проба клонированных голосов из `voices/` (strict vs default vs чистый голос модели) |
| `check_lora_trigger.py` | — | Достаёт trigger-слово обученной LoRA из метаданных safetensors |
| `ru_stress_offline.py` | — | Офлайн-словарь русских ударений (2,9 млн слов) для Chatterbox без spacy; `omographs.txt` — список омографов для ручной разметки |

## Быстрый старт

```powershell
# 1. Подготовка (один раз): ComfyUI запущен, в Settings включён Dev Mode,
#    экспортированы workflow_api.json (Wan 2.2 TI2V-5B I2V) и image_workflow_api.json (Flux)
# 2. Проверка голосов (опционально):  python voices_check.py
# 3. Ночная ферма:
powershell -ExecutionPolicy Bypass -File start.ps1 -NewEpisodes 2
```

Полный цикл одного эпизода вручную:

```powershell
python generate_episode.py --episodes 1                  # сценарий в episodes/
python generate_audio.py --episode episodes\ep001.json --bible story_bible.json --timing-only
python generate_video.py --episode episodes\ep001.json --workflow workflow_api.json --image-workflow image_workflow_api.json --bible story_bible.json --timing output\timing.json
python generate_audio.py --episode episodes\ep001.json --video output\episode_001_final.mp4 --bible story_bible.json
```

## Файлы, не входящие в git

- `ru_stress.sqlite` (~104 МБ, словарь ударений) — сверх лимита GitHub в 100 МБ.
  Положите его рядом с `generate_audio.py` (входит в `series_pipeline_fixed.zip`
  или Release). Без него озвучка работает на встроенном STRESS_MAP.
- `voices/*.wav` — референсы голосов персонажей (в репо лежат примеры).
- `workflow_api.json` / `image_workflow_api.json` в репо — рабочие примеры;
  свои экспортируйте из своей сборки ComfyUI.

## Модульный пульт (новое): веб-управление пайплайном

Пайплайн рефакторится в независимые модули + агенты (ветка `feature/modular-pipeline`,
см. **ARCHITECTURE.md**): сценарий, реплики, звук, картинки (LoRA), видео +
агенты **Режиссёр** (цепь, контроль лимита 2-3 мин, сжатие диалогов) и
**Монтажёр** (финальная сборка + QC). Управление и мониторинг — веб-пульт:

```powershell
pip install fastapi "uvicorn[standard]"
python run_webapp.py            # http://127.0.0.1:8020
# демо без Ollama/ComfyUI/TTS: python run_webapp.py --mock
```

В пульте: карточки модулей (включение в цепи, кнопка «Тест» — одиночный
прогон любого модуля), полный «Прогон» под управлением режиссёра, остановка,
живая консоль движков, редакторы settings.json и story_bible.json.
Проверки каркаса: `python tests/smoke_test.py` (21 проверка, движки не нужны).

## Монтажный редактор (новое): правка серий сцена-за-сценой

Веб-редактор на `/editor` — монтажный стол продюсера: импорт готового
сценария текстом, визуальная разбивка на сцены, правка любой сцены без
пересборки всего эпизода (подробности — **EDITOR_GUIDE.md**):

```text
Импорт сценария → сцены на монтажном столе → инспектор сцены:
  * правка диалогов (кто/что/эмоция) — в epNNN.json с бэкапом
  * раскадровка: разбивка на шоты (план камеры/кадры/кто в кадре) —
    суммы кадров сводятся к контракту timing_core, синхрон с озвучкой
    не ломается
  * перегенерация ОТДЕЛЬНОЙ сцены: видео / кадры LoRA / аудио / диалоги
  * пересборка финального ролика из готовых клипов сцен (ffmpeg concat)
```

Система сама генерирует ролик целиком («Запустить пайплайн» в пульте),
а затем редактор позволяет переделать любую сцену по отдельности. Работает
и в демо-режиме `--mock`: клипы сцен рисуются ffmpeg'ом, все API и файлы
настоящие. REST: `/api/editor/*` (импорт, стол, правки, план шотов,
перегенерация, сборка, раздача артефактов с Range для плеера).
Путь продюсера покрыт тестом: `python tests/editor_smoke_test.py` (30 проверок).

## Гайды

- `VOICES_GUIDE.md` — настройка голосов: Silero vs Chatterbox, референсы,
  ручки живости (exaggeration/cfg/temperature), ударения (словарь + маркеры).
- `LORA_GUIDE.md` — обучение и подключение LoRA-персонажей: trigger-слова,
  сила LoRA, мульти-LoRA сцены (режим inpaint), диагностика «промптных» лиц.
- `EDITOR_GUIDE.md` — монтажный редактор: сценарий рабочей сессии, форматы
  импорта, посценная перегенерация, контракт шотов, сборка финала.
