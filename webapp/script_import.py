#!/usr/bin/env python3
"""Импорт готового сценария в формат эпизода пайплайна (ep-JSON).

Зачем: пользователь пишет сценарий сам (или в другом инструменте) — в свободной
форме или в сценарном формате — и хочет вставить его в монтажный редактор,
не прогоняя LLM-генерацию. Модуль делит текст на сцены, вытаскивает реплики,
достраивает недостающие поля (visual_prompt и пр. — заглушками, которые
пользователь потом правит в редакторе).

Поддерживаемые форматы на входе:
  * JSON эпизода пайплайна (наш ep-JSON) — валидация и починка полей;
  * сценарные заголовки сцен: «СЦЕНА 1. ЛОКАЦИЯ. ВЕЧЕР», «1 ИНТ. МАСТЕРСКАЯ -
    НОЧЬ», «### Сцена 3», «---» — между ними тело сцены;
  * диалог «ИМЯ: реплика» или «ИМЯ (эмоция): реплика» — строки-реплики;
  * имя в кавычках перед репликой (транскрипт): ИМЯ: «реплика».

Результат: dict эпизода (как Episode.model_dump()), предупреждения — списком.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# дефолты согласованы с bible/движками (generate_episode.py)
EMOTIONS = ["нейтрально", "спокойно", "тревожно", "взволнованно", "тихо",
            "громко", "иронично", "холодно", "умоляюще", "с надрывом",
            "радостно"]

SCENE_HEAD_RE = re.compile(
    r"^\s*(?:#+\s*)?(?:сцен[аыу]\s+|scene\s+)?(\d{1,3})\s*[\.:\)]?\s*"
    r"(?:[-–—]\s*)?(.*)$",
    re.IGNORECASE,
)
# имя + (эмоция)? + : / — + реплика; в имени не бывает точек/кавычек — иначе
# это не реплика, а описание («ИНТ. МАСТЕРСКАЯ - НОЧЬ» не спутается с диалогом)
DIALOGUE_RE = re.compile(
    r"^([^\s:.,\"!?()—–-][^:.,\"!?()]{0,40}?)\s*(?:\(([^)]{1,30})\))?\s*[:—]\s*(.+)$")

HEAD_KEYWORDS = ("сцена", "scene", "инт", "интерьер", "ext", "нат", "натура")

TIME_WORDS = ("утро", "день", "вечер", "ночь", "рассвет", "закат", "полдень",
              "полночь", "утром", "днём", "вечером", "ночью")

SEP_LINE_RE = re.compile(r"^[-–—_=*]{3,}\s*$")


def import_script(text: str, episode_number: int = 1,
                  title: str = "", characters: list[str] | None = None,
                  style_prompt: str = "", negative_prompt: str = "") -> tuple[dict, list[str]]:
    """Текст сценария -> (dict эпизода, список предупреждений)."""
    warns: list[str] = []
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return {}, ["пустой сценарий"]

    # 1) это уже ep-JSON?
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            if isinstance(data, dict) and "scenes" in data:
                fixed, w = _fix_ep_json(data, episode_number)
                return fixed, w
            return {}, ["JSON без ключа scenes — не формат эпизода"]
        except json.JSONDecodeError as e:
            warns.append(f"текст похож на JSON, но битый ({e}) — парсю как текст")

    # 2) сценарный текст: находим границы сцен
    raw_scenes = _split_scenes(text, warns)
    if not raw_scenes:
        # нет явных заголовков: одна сцена из всего текста
        raw_scenes = [{"head": "", "lines": [ln for ln in text.split("\n")]},]
        warns.append("заголовков сцен не найдено — весь текст стал одной сценой; "
                     "разбейте вручную в редакторе")

    characters = [c for c in (characters or []) if c]
    scenes = []
    for i, rs in enumerate(raw_scenes, 1):
        sc, w = _scene_from_block(rs, i, characters, style_prompt)
        warns.extend(w)
        scenes.append(sc)
    speakers = sorted({d["character"] for s in scenes for d in s["dialogue"]
                       if d.get("character")})
    if speakers:
        warns.append("говорящие: " + ", ".join(speakers[:12]) +
                     ("…" if len(speakers) > 12 else "") +
                     " — сверьте с персонажами bible (озвучка по имени)")

    words = sum(len(str(d.get("line", "")).split())
                for s in scenes for d in (s.get("dialogue") or []))
    ep = {
        "episode_number": int(episode_number),
        "title": (title or "").strip() or f"Импортированный эпизод {episode_number}",
        "hook": "",
        "scenes": scenes,
        "cliffhanger": "",
        "recap_text": "",
    }
    if words:
        warns.append(f"реплик {sum(len(s['dialogue']) for s in scenes)} "
                     f"({words} слов ≈ {words / 1.9:.0f} c озвучки)")
    return ep, warns


# ------------------------------------------------------------------ разбор

def _split_scenes(text: str, warns: list[str]) -> list[dict]:
    """Границы сцен по заголовкам; возвращает блоки {head, lines}."""
    blocks: list[dict] = []
    cur: dict | None = None
    for ln in text.split("\n"):
        if not ln.strip() and cur is not None:
            cur["lines"].append("")           # пустые строки сохраняем: границы реплик
            continue
        m = SCENE_HEAD_RE.match(ln)
        if m and _looks_like_head(m, ln):
            if cur:
                blocks.append(cur)
            cur = {"head": m.group(2) or "", "num": int(m.group(1)), "lines": []}
        elif cur is not None:
            cur["lines"].append(ln)
    if cur:
        blocks.append(cur)
    return blocks


def _looks_like_head(m: re.Match, ln: str) -> bool:
    """Заголовок сцены, а не реплика «2: что-то»: после номера идёт
    описание-локация (БЕЗ двоеточий и кавычных реплик), или номера вовсе нет."""
    raw = ln.strip()
    if raw.startswith("#"):
        return True                       # «### Сцена 3» — маркдаун-заголовок
    if SEP_LINE_RE.match(raw):
        return True                       # «-------» — разделитель сцен
    rest = (m.group(2) or "").strip()
    has_num_word = any(raw.lower().startswith(w) for w in HEAD_KEYWORDS)
    if not has_num_word and not rest:
        return False                      # голое «5.» без «сцена» — не маркер
    if ":" in (m.group(2) or ""):
        return False                      # «2 ВЕРА: реплика» — реплика, не сцена
    if DIALOGUE_RE.match(ln):
        return False
    return True


def _scene_from_block(rs: dict, idx: int, known_chars: list[str],
                      style_prompt: str = "") -> tuple[dict, list[str]]:
    """Блок текста -> dict сцены (схема Scene из generate_episode.py)."""
    warns = []
    head = rs.get("head", "")
    lines = [ln for ln in rs.get("lines", [])]
    # отрезаем пустой хвост
    while lines and not lines[-1].strip():
        lines.pop()

    location, time_of_day = _parse_head(head)
    dialogue, action_lines, chars_found = [], [], []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        dm = DIALOGUE_RE.match(s)
        if dm and not s.startswith("#"):
            who = dm.group(1).strip()
            emo = (dm.group(2) or "").strip().lower()
            what = dm.group(3).strip().strip('"«»“”')
            if emo not in EMOTIONS:
                if emo:
                    warns.append(f"эмоция «{emo}» не из словаря — заменена на "
                                 f"«нейтрально» (сцена {idx})")
                emo = "нейтрально"
            if what:
                dialogue.append({"character": who, "line": what, "emotion": emo})
                if who not in chars_found:
                    chars_found.append(who)
        else:
            action_lines.append(s)
    if not location:
        location = (action_lines[0][:60] if action_lines else f"локация {idx}")
        if action_lines:
            action_lines = action_lines[1:]
    action = " ".join(action_lines)[:500] or "действие не описано — заполните в редакторе"
    scene = {
        "scene_number": idx,
        "location": location or f"локация {idx}",
        "time_of_day": time_of_day or "день",
        "characters": chars_found or [],
        "layout": {},
        "action": action,
        "dialogue": dialogue,
        "visual_prompt": (style_prompt + " " if style_prompt else "") +
                        "cinematic still, 9:16 vertical" +
                        (", " + location if location else ""),
        "shot_notes": "средний план, статичная камера",
    }
    if not dialogue:
        warns.append(f"сцена {idx}: реплик не найдено")
    return scene, warns


def _parse_head(head: str) -> tuple[str, str]:
    """«МАСТЕРСКАЯ. ВЕЧЕР» / «ИНТ. МАСТЕРСКАЯ - НОЧЬ» -> («мастерская», «ночь»);
    время суток вытаскивается как последнее слово из словаря TIME_WORDS."""
    h = head.strip().strip(" #*-–—")
    h = re.sub(r"^(?:инт\.?|инт|интерьер|ext\.?|ext|нат\.?|нат|натура)\s*"
               r"[.:\-–—]?\s*", "", h, flags=re.IGNORECASE)
    if not h:
        return "", ""
    # дробим по .,;-| и тире: время суток — последний кусок из словаря
    parts = [p.strip(" .,-") for p in re.split(r"[.,;|]|[-–—]|\s{2,}", h) if p.strip(" .,-")]
    time_of_day = ""
    if parts and any(w in parts[-1].lower() for w in TIME_WORDS):
        time_of_day = parts[-1].lower()
        parts = parts[:-1]
    location = " ".join(p for p in parts if p).strip(" .,-")
    return location or "", time_of_day


def _fix_ep_json(data: dict, episode_number: int) -> tuple[dict, list[str]]:
    """Наш ep-JSON: пронумеровать сцены заново, добить дефолты полей."""
    warns = []
    scenes = []
    for i, s in enumerate(data.get("scenes", []), 1):
        sc = {
            "scene_number": i,
            "location": str(s.get("location", f"локация {i}")),
            "time_of_day": str(s.get("time_of_day", "день")),
            "characters": list(s.get("characters", [])) or [],
            "layout": dict(s.get("layout") or {}),
            "action": str(s.get("action", "")) or "действие не описано — заполните в редакторе",
            "dialogue": [
                {"character": str(d.get("character", "?")),
                 "line": str(d.get("line", "")),
                 "emotion": str(d.get("emotion", "нейтрально"))}
                for d in (s.get("dialogue") or [])
            ],
            "visual_prompt": str(s.get("visual_prompt", "")) or "cinematic still, 9:16 vertical",
            "shot_notes": str(s.get("shot_notes", "")) or "средний план, статичная камера",
        }
        scenes.append(sc)
    ep = {
        "episode_number": int(data.get("episode_number", episode_number)),
        "title": str(data.get("title", f"Импортированный эпизод {episode_number}")),
        "hook": str(data.get("hook", "")),
        "scenes": scenes,
        "cliffhanger": str(data.get("cliffhanger", "")),
        "recap_text": str(data.get("recap_text", "")),
    }
    return ep, warns + [f"эпизод-JSON импортирован: сцен {len(scenes)}"]
