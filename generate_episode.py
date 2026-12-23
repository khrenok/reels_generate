#!/usr/bin/env python3
"""
Генератор сценариев ИИ-сериала (локально, через Ollama).

Использование:
    python generate_episode.py                     # следующий эпизод по story_bible.json
    python generate_episode.py --episodes 3        # сразу 3 эпизода
    python generate_episode.py --plan-season 8     # сначала спланировать арку на 8 эпизодов
    python generate_episode.py --model qwen3:32b   # другая модель

Результат: эпизоды в папке episodes/ (JSON сцен + читаемый .md), обновлённый story_bible.json.

Что изменилось:
  - формат серии: до 2 МИНУТ (5-8 сцен, 2-4 реплики по 6-14 слов, бюджет ~180-230 слов
    на эпизод — это ~100-120 секунд озвучки; длительности считает timing_core.py);
  - после генерации работает ВАЛИДАТОР: имена персонажей только из bible, бюджет слов,
    число сцен, дубли номеров сцен. При провале — один автоматический ретрай
    с обратной связью модели, иначе серия уйдёт в рендер с рассинхроном;
  - season_plan.json теперь ЧИТАЕТСЯ с диска: арка, спланированная однажды,
    используется при всех последующих запусках (раньше файл писался и не читался);
  - update_state получает сжатый дайджест эпизода (без промптов и заметок камеры)
    — клиффхэнгер и финал больше не обрезаются лимитом в 6000 символов;
  - перед каждой записью story_bible.json сохраняется бэкап в backups/;
  - сцены получили поле layout (кто слева/справа/в центре) — для двухпроходного
    рендера мульти-LoRA сцен без слияния лиц (см. LORA_GUIDE.md);
  - поле emotion каждой реплики заполняется ФИКСИРОВАННЫМ словарём значений
    (нейтрально, тревожно, тихо, иронично...) — оно напрямую управляет доставкой
    озвучки в generate_audio.py: движок chatterbox меняет exaggeration/cfg по эмоции
    (см. VOICES_GUIDE.md).
"""

import argparse
import json
import shutil
import sys
from pathlib import Path

import ollama
from pydantic import BaseModel, Field, field_validator

BASE_DIR = Path(__file__).parent
# Windows-ферма: пайп/консоль кодируется ANSI-кодировкой (cp1251) — печать
# редких символов роняла скрипт. Переводим потоки в UTF-8 (replace — не ронять).
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

TEMPLATE_PATH = BASE_DIR / "story_bible_template.json"   # ШАБЛОН — редактируете вы, скрипт не трогает
BIBLE_PATH = BASE_DIR / "story_bible.json"               # РАБОЧАЯ память сериала — её меняет скрипт
EPISODES_DIR = BASE_DIR / "episodes"
BACKUPS_DIR = BASE_DIR / "backups"
SEASON_PLAN_PATH = BASE_DIR / "season_plan.json"

DEFAULT_MODEL = "t-tech/T-pro-it-2.1:q4_K_M"   # ollama pull t-tech/T-pro-it-2.1:q4_K_M  (или qwen3:32b / qwen3:30b-a3b)

# Контентный бюджет формата (согласован с timing_core.py и generate_audio.py):
# TTS озвучивает ~1.9 слова/сек, поэтому 250-320 слов -> ~130-170 сек реплик,
# с запасом на стыки сцен серия укладывается в 2-3 минуты (лимит 190 c в start.ps1).
WORDS_PER_EPISODE_MAX = 330
WORDS_PER_EPISODE_TARGET = "250-320"
MIN_LINE_WORDS = 10             # валидатор: реплики короче 10 слов возвращаются на доработку
MIN_SCENES, MAX_SCENES = 4, 10

# ---------- Схемы структурированного вывода ----------

class DialogueLine(BaseModel):
    character: str = Field(description="Имя персонажа — ТОЛЬКО из списка персонажей библии")
    line: str = Field(description="Реплика: 15-25 слов (1-3 предложения), законченная мысль с подтекстом. Никаких реплик из 1-5 слов вроде «Да», «Нет», «Что случилось?»")
    emotion: str = Field(description="Эмоция доставки реплики")

class Scene(BaseModel):
    scene_number: int
    location: str = Field(description="Локация, кратко")
    time_of_day: str = Field(description="Время суток")
    characters: list[str]
    layout: dict[str, str] = Field(
        default_factory=dict,
        description='Кто где стоит в вертикальном кадре: {"Имя": "left|center|right"}. '
                    "Заполняй для сцен с 2+ персонажами, имена — из characters этой сцены",
    )
    action: str = Field(description="Что происходит в сцене, 2-4 предложения: микродействия и настроение. БЕЗ активной жестикуляции, вставаний и ходьбы — видео-модель при активных жестах дорисовывает лишние конечности")
    dialogue: list[DialogueLine] = Field(description="4-8 реплик на сцену — настоящий обмен с подтекстом и развитием; сцена длится 20-35 секунд")
    visual_prompt: str = Field(
        description="Промпт на АНГЛИЙСКОМ для image-модели: описание кадра, стиль, свет, ракурс, 9:16 vertical"
    )
    shot_notes: str = Field(description="Заметки по съёмке: крупность, движение камеры, настроение")

    @field_validator("layout", mode="before")
    @classmethod
    def _layout_none_to_empty(cls, v):
        """Модель иногда присылает null вместо словаря — не роняем весь эпизод."""
        return v or {}

class Episode(BaseModel):
    episode_number: int
    title: str
    hook: str = Field(description="Первые 3 секунды — чем цепляем зрителя")
    scenes: list[Scene] = Field(description="5-7 сцен; суммарно все реплики эпизода — 250-320 слов (серия на 2-3 минуты)")
    cliffhanger: str = Field(description="Чем заканчивается эпизод")
    recap_text: str = Field(description="Одно предложение: о чём был эпизод (для саммари)")

class EpisodePlan(BaseModel):
    episode_number: int
    title: str
    hook: str
    conflict: str
    cliffhanger: str

class SeasonPlan(BaseModel):
    episodes: list[EpisodePlan]

class StateUpdate(BaseModel):
    episode_summary: str
    new_facts: list[str] = Field(description="Новые факты о мире/персонажах")
    open_plotlines: list[str] = Field(description="Актуальные незакрытые линии сюжета")
    character_states: dict[str, str] = Field(description="Имя персонажа -> его состояние после эпизода")

# ---------- Работа с bible ----------

def load_bible() -> dict:
    """Загружает РАБОЧУЮ bible. Если её нет (первый запуск / новый сериал) —
    создаёт копией из шаблона story_bible_template.json."""
    if not BIBLE_PATH.exists():
        if not TEMPLATE_PATH.exists():
            raise FileNotFoundError(
                f"Нет ни рабочей bible ({BIBLE_PATH.name}), ни шаблона ({TEMPLATE_PATH.name}). "
                "Создайте story_bible_template.json — это входной файл вашего сериала."
            )
        shutil.copy(TEMPLATE_PATH, BIBLE_PATH)
        print(f"Создана рабочая bible из шаблона {TEMPLATE_PATH.name}")
    return json.loads(BIBLE_PATH.read_text(encoding="utf-8"))

def save_bible(bible: dict, before_episode: int | None = None):
    """Сохраняет bible. Перед записью кладёт бэкап в backups/ — один неудачный
    update_state больше не способен необратимо испортить память сериала."""
    BACKUPS_DIR.mkdir(exist_ok=True)
    if before_episode is not None:
        shutil.copy(BIBLE_PATH, BACKUPS_DIR / f"bible_before_ep{before_episode:03d}.json")
    BIBLE_PATH.write_text(json.dumps(bible, ensure_ascii=False, indent=2), encoding="utf-8")

def bible_context(bible: dict) -> str:
    """Контекст для промптов: bible + саммари прошлых эпизодов (не полные тексты)."""
    state = bible["current_state"]
    summaries = "\n".join(f"Эп.{s['episode']}: {s['summary']}" for s in state["summaries"][-5:])
    characters = "\n".join(
        f"- {c['name']} ({c['role']}): {c['description']} Речь: {c['speech_style']}"
        for c in bible["characters"]
    )
    rules = "\n".join(f"- {r}" for r in bible["world_rules"])
    open_lines = "\n".join(f"- {p}" for p in state["open_plotlines"]) or "- (нет)"
    char_states = "\n".join(f"- {k}: {v}" for k, v in state["character_states"].items()) or "- начало истории"
    return f"""СЕРИАЛ: «{bible['title']}»
Логлайн: {bible['logline']}
Жанр: {bible['genre']}. Тон: {bible['tone']}
Сеттинг: {bible['setting']}
Формат эпизода: {bible['episode_format']}

ПЕРСОНАЖИ:
{characters}

ПРАВИЛА МИРА:
{rules}

ПРОШЛЫЕ ЭПИЗОДЫ (кратко):
{summaries or 'Это первый эпизод.'}

ОТКРЫТЫЕ СЮЖЕТНЫЕ ЛИНИИ:
{open_lines}

ТЕКУЩЕЕ СОСТОЯНИЕ ПЕРСОНАЖЕЙ:
{char_states}"""

# ---------- Валидация (хронометраж и continuity) ----------

def episode_word_count(ep: Episode) -> int:
    return sum(len(d.line.split()) for s in ep.scenes for d in s.dialogue)

def validate_episode(ep: Episode, bible: dict) -> list[str]:
    """Список проблем, которые ломают пайплайн дальше по цепочке.
    Пустой список = можно отдавать в рендер."""
    problems = []
    bible_names = {c["name"].strip().lower() for c in bible.get("characters", [])}

    if not (MIN_SCENES <= len(ep.scenes) <= MAX_SCENES):
        problems.append(f"сцен {len(ep.scenes)}, а нужно {MIN_SCENES}-{MAX_SCENES}")

    nums = [s.scene_number for s in ep.scenes]
    if len(nums) != len(set(nums)):
        problems.append(f"дублируются номера сцен: {sorted(nums)}")

    unknown = sorted({d.character for s in ep.scenes for d in s.dialogue
                      if d.character.strip().lower() not in bible_names})
    if unknown:
        problems.append(
            "в репликах персонажи, которых нет в bible (у них не будет ни внешности/LoRA в кадре, "
            f"ни голоса озвучки): {', '.join(unknown)}. Используй ТОЛЬКО персонажей из списка")
    for s in ep.scenes:
        scene_unknown = [c for c in s.characters if c.strip().lower() not in bible_names]
        if scene_unknown:
            problems.append(f"сцена {s.scene_number}: неизвестные персонажи в characters: {', '.join(scene_unknown)}")

    # layout: значения и имена должны быть корректны, иначе рендер молча
    # расставит персонажей сам (или нарисует их не там, где ждёт маска inpaint)
    valid_positions = {"left", "center", "right"}
    for s in ep.scenes:
        scene_name_l = {c.strip().lower() for c in s.characters}
        for who, pos in (s.layout or {}).items():
            if who.strip().lower() not in scene_name_l:
                problems.append(f"сцена {s.scene_number}: в layout указан персонаж {who}, "
                                "которого нет в characters этой сцены")
            if str(pos).strip().lower() not in valid_positions:
                problems.append(f"сцена {s.scene_number}: layout[{who}] = {pos} — "
                                "допустимы только left/center/right")

    # короткие реплики — главный источник «ничего не понятно»: возвращаем на доработку
    short_scenes = sorted({s.scene_number for s in ep.scenes for d in s.dialogue
                           if sum(1 for w in d.line.split() if any(ch.isalpha() for ch in w))
                           < MIN_LINE_WORDS})
    if short_scenes:
        problems.append(f"в сценах {short_scenes} есть реплики короче {MIN_LINE_WORDS} слов — "
                        "каждая реплика должна быть 15-25 слов (1-3 предложения): законченная "
                        "мысль с деталью, упрёком, причиной или вопросом")

    wc = episode_word_count(ep)
    if wc > WORDS_PER_EPISODE_MAX:
        problems.append(
            f"реплик на {wc} слов — озвучка займёт ~{wc / 1.9:.0f}+ секунд и серия выйдет за 3 минуты. "
            f"Сократи диалоги до {WORDS_PER_EPISODE_TARGET} слов: меньше сцен, глубже диалоги в каждой "
            f"(реплики по 15-25 слов)")
    return problems

# ---------- Вызовы LLM ----------

def chat_structured(model: str, system: str, user: str, schema, temperature: float, retries: int = 3):
    """Вызов с structured output + ретраи. think=False отключает режим рассуждений
    Qwen3 (иначе контент может прийти пустым — вся генерация уходит в 'мысли')."""
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = ollama.chat(
                model=model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                format=schema.model_json_schema(),
                options={"temperature": temperature, "num_ctx": 16384},
                think=False,
            )
            content = resp.message.content or ""
            if not content.strip():
                raise ValueError("пустой ответ модели")
            return schema.model_validate_json(content)
        except Exception as e:
            last_err = e
            print(f"  Попытка {attempt}/{retries} не удалась ({e}); повторяю...")
    raise RuntimeError(f"Модель не смогла дать валидный JSON за {retries} попыток: {last_err}")

def load_season_plan() -> dict[int, EpisodePlan]:
    """Читает season_plan.json с диска, если он есть. Раньше план сохранялся и
    никогда не читался — арка игнорировалась всеми запусками, кроме того,
    в котором её построили."""
    if not SEASON_PLAN_PATH.exists():
        return {}
    try:
        season = SeasonPlan.model_validate_json(SEASON_PLAN_PATH.read_text(encoding="utf-8"))
        plans = {e.episode_number: e for e in season.episodes}
        print(f"Загружен план арки из season_plan.json ({len(plans)} эпизодов)")
        return plans
    except Exception as e:
        print(f"  (предупреждение: season_plan.json не читается, игнорирую — {e})")
        return {}

def plan_season(model: str, bible: dict, n_episodes: int) -> SeasonPlan:
    system = (
        "Ты — опытный шоураннер сериалов для вертикальных коротких форматов. "
        "Пиши на русском. Планируй так, чтобы каждый эпизод был самостоятельно интересен, "
        "но двигал общую арку. Каждый эпизод заканчивается клиффхэнгером."
    )
    user = (
        f"{bible_context(bible)}\n\n"
        f"Составь план арки из {n_episodes} эпизодов, начиная с эпизода "
        f"{bible['current_state']['last_episode'] + 1}."
    )
    return chat_structured(model, system, user, SeasonPlan, temperature=0.8)

def generate_episode(model: str, bible: dict, number: int, plan_note: str = "",
                     feedback: str = "") -> Episode:
    system = (
        "Ты — сценарист мистического сериала для вертикальных коротких форматов. Пиши на русском.\n"
        "Правила:\n"
        f"- {MIN_SCENES}-{MAX_SCENES} сцен, но лучше 5-7 ГЛУБОКИХ; первая сцена обязана зацепить за 3 секунды; "
        "финал — сильный клиффхэнгер.\n"
        "- ХРОНОМЕТРАЖ: серия длится 2-3 минуты. Каждая сцена — 20-35 секунд экранного времени. "
        f"Суммарный объём ВСЕХ реплик эпизода — {WORDS_PER_EPISODE_TARGET} слов, это целевой коридор.\n"
        "- ДИАЛОГИ — главное. Каждая реплика: 15-25 слов (1-3 предложения). Реплика — ЗАКОНЧЕННАЯ МЫСЛЬ: "
        "утверждение плюс деталь, упрёк, причина или вопрос. Запрещены реплики короче 10 слов вроде "
        "«Нет», «Я не знаю», «Что случилось?». Персонажи спорят, объясняют, скрывают, манипулируют — "
        "у каждой реплики есть подтекст и цель.\n"
        "- ГЛУБИНА: диалог должен читаться как сцена сериала, а не как переписка в чате. Раскрывай "
        "причины и последствия, прошлое персонажей, конкретику (имена, время, предметы, места). "
        "Никакой воды ради длины — только плотная речь.\n"
        "- В каждой сцене 4-8 реплик (если в сцене двое — это настоящий диалог-обмен с развитием, "
        "а не монолог). Молчаливых сцен без реплик — не больше одной на эпизод.\n"
        "- ДЕЙСТВИЯ СПОКОЙНЫЕ: в поле action описывай разговор, взгляды, микромимику, паузы; "
        "НЕ описывай активную жестикуляцию, вставания и ходьбу — видео-модель при них дорисовывает "
        "лишние конечности. Разные планы камеры внутри сцены (общий, средний на говорящем, "
        "крупный на слушателе) пайплайн делает сам, в visual_prompt их описывать не нужно.\n"
        "- ЭМОЦИЯ: в поле emotion каждой реплики — ОДНО короткое значение из списка: "
        "нейтрально, спокойно, тревожно, взволнованно, тихо, громко, иронично, холодно, "
        "умоляюще, с надрывом, радостно. Это значение управляет доставкой при озвучке — "
        "выбирать его надо осмысленно под сцену, выдумывать свои значения нельзя.\n"
        "- ИМЕНА ПЕРСОНАЖЕЙ — только из списка ПЕРСОНАЖИ в библии. Новых персонажей не вводи: "
        "у них не будет ни внешности в кадре, ни голоса озвучки.\n"
        "- РАСКЛАДКА КАДРА: для сцен с 2+ персонажами заполняй layout — {\"Имя\": \"left\"}: "
        "кто в какой трети вертикального кадра стоит. Допустимы только left, center, right. "
        "В кадре максимум 3 персонажа; если сюжет требует больше — покажи третьего "
        "общим планом, со спины или на заднем плане без лица.\n"
        "- Речь каждого персонажа строго в его характере (см. стиль речи в библии): "
        "сдержанная и ироничная героиня не говорит длинными пафосными монологами, "
        "загадочный персонаж недоговаривает, но его фразы всё равно полноценные.\n"
        "- ПРИМЕРЫ реплик нужной плотности и длины (пишем ВСЕ реплики такими):\n"
        "  «Я три недели реставрировала это зеркало и клянусь — вчера в нём не было этой трещины. Она появилась изнутри».\n"
        "  «Ты уверен, что хочешь спускаться в подвал сегодня? После того, что случилось с Мартой, я не хочу оставаться здесь одна».\n"
        "  «Мы оба знаем, кто оставил записку на двери, и оба знаем, почему ты молчишь об этом уже третью неделю».\n"
        "- Пример ПЛОХОЙ реплики (так делать нельзя): «Что?» или «Не может быть» или «Я не знал об этом».\n"
        "- Поле visual_prompt заполняй СТРОГО НА АНГЛИЙСКОМ: это промпт для нейросети-генератора "
        "кадров (описание персонажей, одежды, локации, света, ракурса, cinematic, 9:16 vertical). "
        "В сценах с 2+ персонажами укажи в нём, кто где стоит: 'on the left' / 'on the right'."
    )
    user = (
        f"{bible_context(bible)}\n\n"
        f"Напиши полный сценарий эпизода №{number}."
        + (f"\nПлан этого эпизода из арки: {plan_note}" if plan_note else "")
        + (f"\n\nПРЕДЫДУЩАЯ ПОПЫТКА ОТКЛОНЕНА ВАЛИДАТОРОМ:\n{feedback}\n"
           "Напиши сценарий заново, исправив все перечисленные проблемы." if feedback else "")
    )
    return chat_structured(model, system, user, Episode, temperature=0.85)

def update_state(model: str, bible: dict, episode: Episode) -> StateUpdate:
    """Раньше эпизод уезжал сюда сырым JSON'ом и обрезался до 6000 символов —
    финал и клиффхэнгер систематически выпадали из continuity. Теперь уходит
    дайджест: действия и реплики всех сцен без промптов и заметок камеры."""
    digest = {
        "episode_number": episode.episode_number,
        "title": episode.title,
        "hook": episode.hook,
        "scenes": [
            {
                "scene_number": s.scene_number,
                "location": s.location,
                "time_of_day": s.time_of_day,
                "characters": s.characters,
                "action": s.action,
                "dialogue": [f"{d.character}: {d.line}" for d in s.dialogue],
            }
            for s in episode.scenes
        ],
        "cliffhanger": episode.cliffhanger,
    }
    payload = json.dumps(digest, ensure_ascii=False)
    if len(payload) > 20000:
        payload = payload[:20000] + " ...(обрезано)"
    system = "Ты — редактор continuity сериала. Извлекай из эпизода изменения состояния мира. Пиши на русском."
    user = (
        f"{bible_context(bible)}\n\n"
        f"ВОТ НОВЫЙ ЭПИЗОД №{episode.episode_number} «{episode.title}»:\n"
        f"{payload}\n\n"
        "Извлеки: краткое саммари (1 предложение), новые факты, список АКТУАЛЬНЫХ открытых линий "
        "(закрытые убери), состояние каждого персонажа после эпизода."
    )
    return chat_structured(model, system, user, StateUpdate, temperature=0.0)

# ---------- Сохранение ----------

def save_episode(ep: Episode):
    EPISODES_DIR.mkdir(exist_ok=True)
    stem = f"ep{ep.episode_number:03d}"
    (EPISODES_DIR / f"{stem}.json").write_text(
        json.dumps(ep.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    md = [f"# Эпизод {ep.episode_number}: {ep.title}\n", f"**Хук:** {ep.hook}\n"]
    for s in ep.scenes:
        md.append(f"## Сцена {s.scene_number} — {s.location}, {s.time_of_day}")
        md.append(f"*{s.action}*\n")
        for d in s.dialogue:
            md.append(f"**{d.character}** ({d.emotion}): {d.line}")
        md.append(f"\n> Визуал: `{s.visual_prompt}`")
        md.append(f"> Камера: {s.shot_notes}\n")
    md.append(f"**Клиффхэнгер:** {ep.cliffhanger}")
    (EPISODES_DIR / f"{stem}.md").write_text("\n".join(md), encoding="utf-8")
    print(f"  Сохранено: episodes/{stem}.json + .md")

# ---------- Main ----------

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--episodes", type=int, default=1, help="сколько эпизодов сгенерировать")
    p.add_argument("--plan-season", type=int, metavar="N", help="сначала спланировать арку на N эпизодов")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--reset", action="store_true",
                   help="стереть рабочую память сериала и начать заново с шаблона story_bible_template.json")
    args = p.parse_args()

    if args.reset:
        if not TEMPLATE_PATH.exists():
            raise FileNotFoundError(f"Нет шаблона {TEMPLATE_PATH.name}")
        shutil.copy(TEMPLATE_PATH, BIBLE_PATH)
        print(f"Рабочая bible сброшена на шаблон {TEMPLATE_PATH.name}")
        if args.episodes == 1 and not args.plan_season:
            print("Только сброс (без генерации). Для генерации добавьте --episodes N")
            return

    bible = load_bible()

    plans: dict[int, EpisodePlan] = load_season_plan()  # арка с диска
    if args.plan_season:
        print(f"Планирую арку на {args.plan_season} эпизодов ({args.model})...")
        season = plan_season(args.model, bible, args.plan_season)
        plans.update({e.episode_number: e for e in season.episodes})  # свежий план главнее
        SEASON_PLAN_PATH.write_text(season.model_dump_json(indent=2), encoding="utf-8")
        print("  План сохранён: season_plan.json")
        for e in season.episodes:
            print(f"  Эп.{e.episode_number}: {e.title} — {e.hook}")

    for _ in range(args.episodes):
        number = bible["current_state"]["last_episode"] + 1
        plan_note = ""
        if number in plans:
            pl = plans[number]
            plan_note = f"«{pl.title}». Конфликт: {pl.conflict}. Клиффхэнгер: {pl.cliffhanger}"
        else:
            print("  (для этого эпизода нет пункта плана арки — пишу свободно)")

        print(f"\nГенерирую эпизод №{number}...")
        ep, problems = None, []
        for attempt in (1, 2):  # генерация + один ретрай с обратной связью
            ep = generate_episode(args.model, bible, number, plan_note, feedback="; ".join(problems))
            ep.episode_number = number
            problems = validate_episode(ep, bible)
            if not problems:
                break
            if attempt == 1:
                print("  Валидатор нашёл проблемы, перегенерирую с обратной связью:")
                for pr in problems:
                    print(f"    - {pr}")

        wc = episode_word_count(ep)
        if problems:
            print("  ВНИМАНИЕ: после ретрая проблемы остались (эпизод сохранён как есть):")
            for pr in problems:
                print(f"    - {pr}")
            print("  Рекомендация: отредактируйте episodes/"
                  f"ep{number:03d}.json вручную перед рендером.")
        print(f"  Объём реплик: {wc} слов (~{wc / 1.9:.0f} сек озвучки)")

        save_episode(ep)

        print("Обновляю story bible...")
        upd = update_state(args.model, bible, ep)
        state = bible["current_state"]
        save_bible(bible, before_episode=number)   # бэкап ДО перезаписи памяти сериала
        state["last_episode"] = number
        state["open_plotlines"] = upd.open_plotlines
        state["character_states"] = upd.character_states
        state["summaries"].append({"episode": number, "summary": upd.episode_summary})
        save_bible(bible)
        print(f"Готово. Эпизод №{number}: «{ep.title}»")

if __name__ == "__main__":
    main()
