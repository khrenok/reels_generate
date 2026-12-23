#!/usr/bin/env python3
"""
Контур 2: автогенерация видео-эпизода из JSON-сценария через ComfyUI API.
Под RTX 5080 (16 ГБ): стартовые кадры Flux + анимация Wan 2.2 TI2V-5B (720P @ 24 fps),
склейка ffmpeg. Формат серии: 2-3 минуты.

Подготовка (один раз):
  1. ComfyUI запущен (run_nvidia_gpu.bat)
  2. В ComfyUI: Settings -> Dev Mode
  3. Экспорт (Workflow -> Export (API)):
       - Wan 2.2 TI2V-5B ИМЕННО I2V-варианта -> workflow_api.json
        (обязательна нода LoadImage -> WanImageToVideo.start_image; conditioning
         сэмплера — от ВЫХОДОВ WanImageToVideo, а не напрямую от CLIPTextEncode:
         кадр вшивается в conditioning именно этой нодой; latent_image сэмплера —
         тоже от её выхода latent. T2V-экспорт молча отбрасывает кадры — скрипт
         при старте проверяет всю цепочку и кричит в лог о любой разводке)
       - Flux image-воркфлоу (с LoraLoader при LoRA-персонажах) -> image_workflow_api.json
  4. timing_core.py лежит рядом с этим скриптом
  5. pip install requests pillow   (pillow — для масок мульти-LoRA inpaint)

Использование:
  python generate_video.py --episode ep001.json --workflow workflow_api.json \
      --image-workflow image_workflow_api.json --bible story_bible.json \
      --timing ep001_output/timing.json --out output/ep001

Что изменилось относительно старой версии:
  - СЦЕНЫ ДЛИННЕЕ ~10 С рендерятся НЕСКОЛЬКИМИ ЧАНКАМИ с I2V-сшивкой: последний кадр
    чанка N (извлекаем ffmpeg'ом) становится стартовым кадром чанка N+1. Так серия
    укладывается в лимит серии, не упираясь в лимит Wan 241 кадра;
  - длины чанков считает ТОЛЬКО timing_core.py (общий модуль с generate_audio.py) —
    аудио-таймлайн всегда совпадает с видео;
  - кэш кадров/клипов инвалидируется ПО СОДЕРЖИМОМУ (хеш промптов+настроек в .meta.json),
    правка сценария/bible больше не подхватывает старые кадры; есть --force;
  - таймауты и ретраи на все запросы к ComfyUI + лимит ожидания чанка: ночная ферма
    больше не зависает намертво на одном рендере;
  - дефолт 704x1280 — нативный вертикальный 720P Wan 2.2 TI2V-5B (для 5080 16 ГБ);
    вернуть компактный режим: --width 480 --height 832 --frame-width 480 --frame-height 832;
  - LoRA: поддержка LoraLoaderModelOnly, сортировка нод без краша на нечисловых id,
    strength по умолчанию 0.9 (как в гайде);
  - МУЛЬТИ-LoRA БЕЗ СЛИЯНИЯ ЛИЦ: сцены с 2+ LoRA-персонажами рендерятся ПО-ПРОХОДНО
    (--multi-lora inpaint, включён по умолчанию): композиционный кадр с LoRA ТОЛЬКО
    первого персонажа, затем inpaint зоны каждого следующего персонажа с LoRA
    ТОЛЬКО этого персонажа. В каждом проходе активна ровно одна LoRA — \u00abусреднённое лицо\u00bb
    невозможно по построению. Позиции — из поля layout сцены (left/center/right),
    при отсутствии расставляются автоматически; маски генерируются сами (pillow);
    inpaint-вариант workflow строится АВТОМАТИЧЕСКИ из вашего image_workflow_api.json
    (имена моделей/VAE наследуются — отдельный шаблон на ферме не нужен);
  - промпт кадра очищен от SDXL-наследия (\u00abmasterpiece, best quality\u00bb Flux'у не нужен);
  - ПРОМПТ ДВИЖЕНИЯ больше НЕ повторяет внешность персонажей: в I2V она уже в
    стартовом кадре, а несовпадение текста с кадром заставляло Wan \u00abперелепливать\u00bb
    персонажа (двоение рук, морфинг). Откат: --motion-with-appearance. При старте
    печатаются настройки сэмплера с предупреждениями о значениях, дающих артефакты
    движения (штатный шаблон 5B: steps=20, cfg=1.0, uni_pc/simple, shift=8.0).
"""

import argparse
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import requests

try:
    from PIL import Image as PILImage, ImageFilter as PILImageFilter
    PIL_OK = True
except ImportError:          # без pillow мульти-LoRA inpaint недоступен —
    PIL_OK = False           # скрипт сам откатится на цепочку LoRA с предупреждением

sys.path.insert(0, str(Path(__file__).parent))
import timing_core as tc

# Windows-ферма: пайп/консоль кодируется ANSI-кодировкой (cp1251), где нет
# \u00ab\u2264\u00bb, \u00ab\u2212\u00bb, \u00ab\u2248\u00bb — print таких символов РОНЯЛ движок (UnicodeEncodeError).
# Переводим потоки в UTF-8; replace — прямой запуск с cp1251-консоли не роняет print.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

COMFY = "http://127.0.0.1:8188"
REQ_TIMEOUT = (10, 600)   # (connect, read) — чтение долгое: ComfyUI отдаёт видео не сразу

# Стиль и паспорта персонажей больше НЕ хардкодятся здесь —
# они живут в story_bible.json сериала (параметр --bible).
# Ниже только аварийные значения по умолчанию, если bible не указан.
DEFAULT_STYLE = "photorealistic, cinematic film still, live action movie, film grain"
DEFAULT_NEGATIVE = (
    "cartoon, anime, animation, 3d render, illustration, drawing, painting, "
    "blurry, low quality, watermark, text, logo, static, motionless, flickering"
)

MOTION_SUFFIX = (", subtle cinematic motion, smooth camera movement, "
                 "consistent body proportions, gentle natural gestures, "
                 "one continuous take, 9:16 vertical")

# Раскладка мульти-персонажных кадров (поле layout сцены из generate_episode.py)
VALID_POSITIONS = ("left", "center", "right")
POSITION_ROTATION = ("left", "right", "center")
POSITION_PHRASE = {
    "left": "standing on the left side of the frame",
    "right": "standing on the right side of the frame",
    "center": "in the center of the frame",
}


# ---------- Конфигурация из bible ----------

def load_visual_config(bible_path: str | None) -> tuple[str, str, dict]:
    """Читает visual_style и персонажей из story_bible.json.
    Возвращает (style_prompt, negative_prompt,
                {имя: {"appearance": ..., "trigger": ..., "lora": ...}})."""
    if not bible_path:
        return DEFAULT_STYLE, DEFAULT_NEGATIVE, {}
    bible = json.loads(Path(bible_path).read_text(encoding="utf-8"))
    vs = bible.get("visual_style", {})
    style = vs.get("style_prompt_en", DEFAULT_STYLE)
    negative = vs.get("negative_prompt_en", DEFAULT_NEGATIVE)
    sheet = {}
    for c in bible.get("characters", []):
        if c.get("appearance_en"):
            sheet[c["name"]] = {
                "appearance": c["appearance_en"],
                "trigger": c.get("trigger_en", ""),
                "lora": c.get("lora_file", ""),
            }
    return style, negative, sheet


def load_workflow(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------- Работа с workflow ----------

def find_nodes(wf: dict, class_type: str) -> dict:
    """Все ноды заданного типа: {node_id: node}."""
    return {nid: n for nid, n in wf.items() if n.get("class_type") == class_type}


def _node_order_key(nid: str):
    """Сортировка id нод: числовые раньше и по порядку, нечисловые — после (без краша int())."""
    try:
        return (0, int(nid), "")
    except (TypeError, ValueError):
        return (1, 0, str(nid))


def _backward(wf: dict, starts: list) -> set:
    """Все ноды, достижимые назад по проводам от стартовых id (BFS по inputs)."""
    seen, stack = set(), [str(s) for s in starts]
    while stack:
        nid = stack.pop()
        if nid in seen or nid not in wf:
            continue
        seen.add(nid)
        for v in wf[nid].get("inputs", {}).values():
            if isinstance(v, list) and v:
                stack.append(str(v[0]))
    return seen


def _model_reachable(wf: dict) -> set:
    """Ноды в MODEL-цепочке, реально доходящей до сэмплера, который даёт картинку.

    ComfyUI в API-формате исполняет только ноды, достижимые от выходных нод:
    LoraLoader, НЕ врезанный в MODEL-цепочку (Load Diffusion Model -> LoraLoader ->
    KSampler/BasicGuider), молча пропускается — lora_name в нём просто игнорируется,
    картинка генерируется без LoRA и без единой ошибки. Отсюда симптом \u00abперсонажи
    чисто промптосгенерированные\u00bb при формально заполненных LoRA-нодах."""
    outs = [nid for nid, n in wf.items()
            if any(k in n.get("class_type", "").lower()
                   for k in ("save", "preview", "videocombine", "output"))]
    if outs:
        executed = _backward(wf, outs)
        starts = [str(wf[nid]["inputs"]["model"][0]) for nid in executed
                  if isinstance(wf[nid].get("inputs", {}).get("model"), list)
                  and wf[nid]["inputs"]["model"]]
    else:  # выходную ноду не распознали — берём все model-провода как раньше
        starts = [str(n["inputs"]["model"][0]) for n in wf.values()
                  if isinstance(n.get("inputs", {}).get("model"), list)
                  and n["inputs"]["model"]]
    return _backward(wf, starts)


def _walk_to_text(wf: dict, start_ref: list, slot: str = "") -> str | None:
    """Идёт по проводам CONDITIONING вглубь, пока не найдёт ноду с текстовым
    входом 'text' (CLIPTextEncode). В Wan 2.2 I2V провод идёт ЧЕРЕЗ
    WanImageToVideo (кадр вшивается в conditioning именно этой нодой), поэтому
    при обходе приоритет у провода с тем же именем слота (positive -> positive),
    иначе легко перепутать позитивный CLIPTextEncode с негативным."""
    seen = set()
    queue = [(str(start_ref[0]), slot)]
    while queue:
        nid, slot = queue.pop(0)
        if nid in seen or nid not in wf:
            continue
        seen.add(nid)
        inputs = wf[nid].get("inputs", {})
        if "text" in inputs:
            return nid
        if slot and isinstance(inputs.get(slot), list) and inputs[slot]:
            queue.insert(0, (str(inputs[slot][0]), slot))    # приоритет: тот же слот
        for k, v in inputs.items():
            if k != slot and isinstance(v, list) and v:
                queue.append((str(v[0]), k))
    return None


def _sampler_text_node(wf: dict, input_name: str) -> str | None:
    """Находит ноду CLIPTextEncode, питающую вход positive/negative сэмплера
    (KSampler / SamplerCustom и т.п.). Провод может идти через промежуточные
    ноды — в Wan 2.2 I2V conditioning проходит сквозь WanImageToVideo."""
    for n in wf.values():
        ct = n.get("class_type", "")
        if "Sampler" in ct or "SamplerCustom" in ct:
            ref = n.get("inputs", {}).get(input_name)
            if isinstance(ref, list) and ref:
                return _walk_to_text(wf, ref, input_name)
    return None


def _positive_sources(wf: dict) -> list:
    """Все ноды, чей выход питает чей-то вход 'positive' (для проверки достижимости)."""
    starts = []
    for n in wf.values():
        inp = n.get("inputs", {})
        if "positive" in inp and isinstance(inp["positive"], list) and inp["positive"]:
            starts.append(str(inp["positive"][0]))
    return starts


def set_prompt(wf: dict, text: str):
    """Подменяет ПОЗИТИВНЫЙ промпт: идём по проводу от входа 'positive'
    сэмплера к текстовой ноде. Fallback — самый длинный CLIPTextEncode
    (так бывает во Flux-воркфлоу на SamplerCustomAdvanced); если выбранная
    эвристикой нода НЕ подключена к positive — кадр рендерился бы со СТАРЫМ
    текстом из экспорта (тихая порча стиля/сцены), поэтому это ошибка."""
    nid = _sampler_text_node(wf, "positive")
    if nid is None or "text" not in wf.get(nid, {}).get("inputs", {}):
        candidates = find_nodes(wf, "CLIPTextEncode")
        if not candidates:
            raise RuntimeError("В workflow не найдено нод CLIPTextEncode")
        nid = max(candidates, key=lambda i: len(str(candidates[i]["inputs"].get("text", ""))))
        starts = _positive_sources(wf)
        if starts and nid not in _backward(wf, starts):
            raise RuntimeError(
                f"Позитивный промпт не удалось привязать к сэмплеру: нода {nid} не "
                "подключена к входу positive — кадр рендерился бы со СТАРЫМ текстом "
                "из экспорта (стиль и сцена не поменяются). Подключите CLIPTextEncode "
                "к positive (во Flux — через FluxGuidance/BasicGuider) и переэкспортируйте "
                "workflow (Workflow -> Export API).")
        print(f"  (предупреждение: позитив найден эвристикой, нода {nid})")
    wf[nid]["inputs"]["text"] = text
    return nid


def set_negative(wf: dict, text: str, protect: set | None = None):
    """Подменяет НЕГАТИВНЫЙ промпт по проводу от входа 'negative' сэмплера.
    Во Flux-воркфлоу негатива может не быть — молча пропускаем.
    protect — ноды, которые трогать нельзя: в штатном Flux-шаблоне negative
    идёт через ConditioningZeroOut от ТОЙ ЖЕ текстовой ноды, что питает
    positive; запись негатива туда затирала бы позитивный промпт сцены —
    Flux буквально рисовал текст негатива (\u00abcartoon, anime...\u00bb), кадры
    выходили мультиками при фотореалистичном bible."""
    nid = _sampler_text_node(wf, "negative")
    if nid and "text" in wf.get(nid, {}).get("inputs", {}):
        if protect and nid in protect:
            print("  (Flux: негатив обнулён ConditioningZeroOut от позитивной ноды — "
                  "подстановка негатива пропущена, позитив не тронут)")
            return
        wf[nid]["inputs"]["text"] = text


def set_random_seed(wf: dict):
    """Рандомизирует сиды — иначе при зафиксированном сиде из экспорта
    все прогоны дают почти одинаковое движение/кадры."""
    for n in wf.values():
        inp = n.get("inputs", {})
        for key in ("seed", "noise_seed"):
            if key in inp and isinstance(inp[key], int):
                inp[key] = random.randint(0, 2**32 - 1)


# ---------- Промпты ----------

def _characters_block(scene: dict, sheet: dict, use_trigger: bool) -> list[str]:
    """Описания персонажей сцены. use_trigger=True — для кадров (Flux+LoRA):
    триггер-слово активирует LoRA лица. use_trigger=False — для видео
    (Wan без LoRA): полное текстовое описание. Персонажи, которых нет в bible,
    молча пропускаются — валидатор в generate_episode.py отлавливает их заранее."""
    parts = []
    scene_chars = [c.strip().lower() for c in scene.get("characters", [])]
    for name, info in sheet.items():
        if name.strip().lower() in scene_chars:
            if use_trigger and info.get("trigger"):
                parts.append(f"{info['trigger']}, {info['appearance']}")
            else:
                parts.append(info["appearance"])
    return parts


def build_scene_prompt(scene: dict, style: str, sheet: dict,
                       with_appearance: bool = False, motion_clause: str = "") -> str:
    """Промпт движения для Wan: визуал + действие + стиль.

    В I2V внешность УЖЕ в стартовом кадре, поэтому appearance_en по умолчанию
    НЕ подставляется: когда текст описывает человека чуть другого, чем на кадре
    (одежда/причёска не совпали с интерпретацией Flux), Wan пытается
    \u00abперелепить\u00bb персонажа под текст — отсюда двоение рук, морфинг и рваное
    движение. with_appearance=True возвращает старое поведение (T2V без кадра).
    motion_clause — движение под план шота (раскадровка)."""
    parts = []
    if with_appearance:
        parts += _characters_block(scene, sheet, use_trigger=False)
    parts.append(scene.get("visual_prompt", ""))
    parts.append(scene.get("action", ""))
    if motion_clause:
        parts.append(motion_clause)
    parts.append(style)
    return ", ".join(p for p in parts if p) + MOTION_SUFFIX


def build_image_prompt(scene: dict, style: str, sheet: dict) -> str:
    """Промпт стартового кадра (Flux): LoRA-триггеры + внешность + визуал + стиль.
    Без SDXL-наследия вроде 'masterpiece, best quality' — Flux'у это не нужно."""
    parts = _characters_block(scene, sheet, use_trigger=True)
    parts.append(scene.get("visual_prompt", ""))
    parts.append(style)
    parts.append("sharp focus, detailed face, detailed eyes, natural skin texture, "
                 "cinematic still, vertical composition, 9:16")
    return ", ".join(p for p in parts if p)


# ---------- Раскадровка: сцена -> шоты с разными планами камеры ----------

FRAMING_FRAME = {
    # приставка к visual_prompt сцены для кадра шота (Flux)
    "two_shot": "",  # общий план — visual_prompt сцены его уже описывает
    "speaker": "medium shot, single person centered in frame, ",
    "reaction": "close-up portrait, single person fills the frame, ",
    "closeup": "close-up portrait, single person fills the frame, ",
}
FRAMING_MOTION = {
    # добавка к промпту движения (Wan) под план шота
    "two_shot": "",
    "speaker": "the person speaks calmly with subtle head movements and natural facial expressions",
    "reaction": "the person listens quietly, subtle facial reactions, minimal movement",
    "closeup": "the person speaks calmly with subtle facial expressions",
}


def make_frame_prefix(n: int, si: int) -> str:
    """Имена файлов шота: кадры/клипы сцены N шота SI (scene_03_s02.png/.mp4)."""
    return f"scene_{n:02d}_s{si:02d}"


def scene_lines(timing: dict | None, n: int, scene: dict, dlg: float) -> list[dict]:
    """Реплики сцены с таймингами (сек от НАЧАЛА сцены), по порядку.
    Точный путь — timing.json["lines"] (пишет generate_audio.py, там известны
    реальные длительности TTS). Старый timing.json без "lines" ->
    пропорциональный расклад dialogue_seconds по длине текста реплик."""
    exact = [l for l in (timing or {}).get("lines", []) if l.get("scene_number") == n]
    if exact:
        return [{"character": l["character"], "line": l.get("line", ""),
                 "start": float(l["start"]), "dur": float(l["seconds"])} for l in exact]
    raw = scene.get("dialogue", []) or []
    if not raw:
        return []
    weights = [max(len(str(d.get("line", ""))), 1) for d in raw]
    speech = max(dlg - tc.PAUSE_BETWEEN_LINES * (len(raw) - 1), 0.5 * len(raw))
    t, out = tc.SCENE_START_PAD, []
    for d, w in zip(raw, weights):
        dur = speech * w / sum(weights)
        out.append({"character": d.get("character", ""), "line": d.get("line", ""),
                    "start": round(t, 2), "dur": round(dur, 2)})
        t += dur + tc.PAUSE_BETWEEN_LINES
    return out


def assign_shots(shot_frames: list[int], lines: list[dict], fps: int) -> list[dict]:
    """Раскладывает реплики по шотам: шот с окном [t0, t1) забирает реплики,
    которые НАЧИНАЮТСЯ внутри окна (реплика может перетечь через склейку —
    это штатный монтажный \u00abотвод\u00bb камеры на слушателя). Последний шот
    забирает остаток. Гарантия: каждая реплика числится ровно в одном шоте,
    порядок сохранён."""
    shots, li, t0 = [], 0, 0.0
    for si, fr in enumerate(shot_frames):
        t1 = t0 + fr / fps
        my = []
        while li < len(lines) and lines[li]["start"] < t1 - 1e-6:
            my.append(li)
            li += 1
        if si == len(shot_frames) - 1:
            my.extend(range(li, len(lines)))
            li = len(lines)
        shots.append({"lines": my, "t0": round(t0, 2), "t1": round(t1, 2)})
        t0 = t1
    if li < len(lines):  # страховка от погрешностей округления
        shots[-1]["lines"].extend(range(li, len(lines)))
    return shots


def plan_framing(scene: dict, shots: list[dict], lines: list[dict]) -> list[dict]:
    """Кинематографическая грамматика диалогов: первый и последний шоты сцены —
    общий план (оба в кадре), говорящий — средний план, каждый третий шот
    говорящего — крупный план слушателя (реакция). Соло-сцена: каждый третий
    шот — крупный план говорящего. Возвращает те же dict с kind/subject/frames."""
    chars = [str(c) for c in scene.get("characters", [])]
    duo = len(chars) >= 2
    out, speaker_run = [], 0
    for i, sh in enumerate(shots):
        sp = lines[sh["lines"][0]]["character"] if sh["lines"] else None
        kind = "speaker"
        if duo and (i == 0 or i == len(shots) - 1):
            kind = "two_shot"
        elif sp is None:
            kind = "reaction"
        elif speaker_run >= 2 and speaker_run % 3 == 2:
            if duo:
                kind = "reaction"
                other = [c for c in chars if c.strip().lower() != sp.strip().lower()]
                sp = other[0] if other else sp
            else:
                kind = "closeup"
        if kind == "speaker":
            speaker_run += 1
        out.append({"kind": kind, "subject": sp, "frames": sh.get("frames"),
                    "lines": sh["lines"], "t0": sh["t0"], "t1": sh["t1"]})
    return out


def _shot_scene(scene: dict, shot: dict) -> dict:
    """Сцена, урезанная до персонажей шота: в solo-шотах multi-LoRA inpaint
    не должен дорисовывать тех, кто за кадром."""
    if shot.get("subject") and shot["kind"] in ("speaker", "reaction", "closeup"):
        sc = dict(scene)
        sc["characters"] = [shot["subject"]]
        return sc
    return scene


def build_shot_frame_prompt(scene: dict, shot: dict, style: str, sheet: dict) -> str:
    """Кадровый промпт шота: приставка плана камеры + триггеры/внешность ТОЛЬКО
    присутствующих в кадре + визуал сцены + стиль."""
    sc = dict(_shot_scene(scene, shot))
    sc["visual_prompt"] = (FRAMING_FRAME[shot["kind"]]
                           + scene.get("visual_prompt", "")).strip(", ")
    return build_image_prompt(sc, style, sheet)


def build_shot_motion_prompt(scene: dict, shot: dict, style: str, sheet: dict,
                             with_appearance: bool = False) -> str:
    """Промпт движения шота: базовый промпт сцены + движение под план шота."""
    return build_scene_prompt(scene, style, sheet, with_appearance=with_appearance,
                              motion_clause=FRAMING_MOTION[shot["kind"]])


def _sheet_get(sheet: dict, name: str) -> dict | None:
    """Паспорт персонажа по имени без учёта регистра (или None)."""
    key = name.strip().lower()
    for k, v in sheet.items():
        if k.strip().lower() == key:
            return v
    return None


def build_compose_prompt(scene: dict, style: str, sheet: dict,
                         anchor_name: str, layout: dict) -> str:
    """Промпт композиционного прохода мульти-LoRA режима.
    Триггер LoRA — ТОЛЬКО у якорного персонажа; остальные описаны текстом
    с позицией из layout, чтобы Flux расставил людей по кадру,
    не смешивая лица (у остальных LoRA в этом проходе неактивны)."""
    anchor_l = anchor_name.strip().lower()
    parts = []
    for name in scene.get("characters", []):
        info = _sheet_get(sheet, name)
        if not info:
            continue
        phrase = POSITION_PHRASE.get(layout.get(name.strip().lower(), ""), "")
        if name.strip().lower() == anchor_l and info.get("trigger"):
            parts.append(", ".join(p for p in (info["trigger"], info["appearance"], phrase) if p))
        else:
            parts.append(", ".join(p for p in (info["appearance"], phrase) if p))
    parts.append(scene.get("visual_prompt", ""))
    # явный счётчик людей: visual_prompt может описывать сцену в единственном
    # числе («девушка сидит на диване») — тогда Flux рисует ОДНОГО персонажа
    # и зона второго остаётся занятой первым (inpaint его «не заменяет»)
    n_desc = len(parts) - 1
    if n_desc >= 2:
        parts.append(f"exactly {n_desc} different people in the frame, nobody missing, "
                     "no duplicate persons")
    parts.append(style)
    parts.append("clearly separated characters, each person fully visible, "
                 "sharp focus, detailed faces, cinematic still, vertical composition, 9:16")
    return ", ".join(p for p in parts if p)


def build_inpaint_prompt(scene: dict, style: str, sheet: dict,
                         char_name: str, pos: str) -> str:
    """Промпт inpaint-прохода одного персонажа: его триггер + внешность + позиция
    + общий контекст сцены (свет/фон) + требование бесшовно вписаться в кадр."""
    info = _sheet_get(sheet, char_name)
    if not info:
        raise RuntimeError(f"персонаж {char_name} не найден в bible")
    parts = []
    if info.get("trigger"):
        parts.append(info["trigger"])
    parts.append(info["appearance"])
    parts.append(POSITION_PHRASE.get(pos, ""))
    parts.append(scene.get("visual_prompt", ""))
    parts.append(style)
    parts.append("seamlessly blended with the rest of the image, matching lighting "
                 "and color grading, sharp focus, detailed face, detailed eyes")
    return ", ".join(p for p in parts if p)


# ---------- Кэш: хеши и мета-файлы ----------

def stable_hash(*parts) -> str:
    return hashlib.sha1("||".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:12]


def file_hash(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:12]


def _meta_path(target: Path) -> Path:
    return target.with_suffix(target.suffix + ".meta.json")


def cache_ok(target: Path, key: str, force: bool) -> bool:
    """Кэш валиден, только если файл существует И его хеш-ключ совпадает
    с ключом текущей задачи (промпты, размеры, LoRA, workflow)."""
    if force or not target.exists():
        return False
    mp = _meta_path(target)
    if not mp.exists():
        return False
    try:
        return json.loads(mp.read_text(encoding="utf-8")).get("key") == key
    except Exception:
        return False


def save_meta(target: Path, key: str, extra: dict | None = None):
    d = {"key": key}
    if extra:
        d.update(extra)
    _meta_path(target).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

# ---------- Сеть: ComfyUI API с таймаутами и ретраями ----------

def req(fn, retries: int = 3, backoff: float = 10.0):
    """Обёртка с ретраями на сетевые сбои — ночная ферма не должна падать
    из-за одного моргнувшего соединения."""
    last = None
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except requests.RequestException as e:
            last = e
            print(f"\n  (ComfyUI/сеть: {e}; попытка {attempt}/{retries})")
            if attempt < retries:
                time.sleep(backoff)
    raise RuntimeError(f"ComfyUI недоступен после {retries} попыток: {last}")


def upload_image(path: Path) -> str:
    """Заливает стартовый кадр в ComfyUI, возвращает имя файла."""
    with open(path, "rb") as f:
        r = req(lambda: requests.post(f"{COMFY}/upload/image",
                                      files={"image": f}, data={"overwrite": "true"},
                                      timeout=REQ_TIMEOUT))
    r.raise_for_status()
    return r.json()["name"]


def queue_prompt(wf: dict) -> str:
    r = req(lambda: requests.post(f"{COMFY}/prompt", json={"prompt": wf}, timeout=REQ_TIMEOUT))
    r.raise_for_status()
    return r.json()["prompt_id"]


def wait_done(prompt_id: str, poll: int = 5, max_wait: int = 1800) -> dict:
    """Ожидание результата с ЛИМИТОМ: зависший рендер больше не блокирует ферму навсегда."""
    print("  рендеринг", end="", flush=True)
    deadline = time.time() + max_wait
    while True:
        if time.time() > deadline:
            raise RuntimeError(
                f"ComfyUI не завершил задачу за {max_wait} c (prompt_id={prompt_id}). "
                "Проверьте очередь/логи ComfyUI или увеличьте --max-wait")
        h = req(lambda: requests.get(f"{COMFY}/history/{prompt_id}", timeout=REQ_TIMEOUT)).json()
        if prompt_id in h and h[prompt_id].get("status", {}).get("completed"):
            print(" готово")
            return h[prompt_id]
        if prompt_id in h and h[prompt_id].get("status", {}).get("status_str") == "error":
            raise RuntimeError(f"ComfyUI вернул ошибку: {json.dumps(h[prompt_id])[:800]}")
        print(".", end="", flush=True)
        time.sleep(poll)


def collect_outputs(history: dict, out_dir: Path, prefix: str) -> list[Path]:
    """Скачивает все видео/картинки из результата."""
    saved = []
    for node_out in history.get("outputs", {}).values():
        for kind in ("videos", "gifs", "images"):
            for item in node_out.get(kind, []):
                url = (f"{COMFY}/view?filename={urllib.parse.quote(item['filename'])}"
                       f"&subfolder={urllib.parse.quote(item.get('subfolder', ''))}"
                       f"&type={item.get('type', 'output')}")
                ext = Path(item["filename"]).suffix
                dest = out_dir / f"{prefix}{ext}"
                r = req(lambda: requests.get(url, timeout=REQ_TIMEOUT))
                r.raise_for_status()
                dest.write_bytes(r.content)
                saved.append(dest)
    return saved


# ---------- LoRA ----------

def find_lora_nodes(wf: dict) -> dict:
    """LoraLoader И LoraLoaderModelOnly (второй не имеет strength_clip — учитываем)."""
    nodes = find_nodes(wf, "LoraLoader")
    nodes.update(find_nodes(wf, "LoraLoaderModelOnly"))
    return nodes


def scene_lora_characters(scene: dict, sheet: dict) -> list[tuple[str, dict]]:
    """Персонажи сцены с LoRA в порядке bible: [(имя, {appearance, trigger, lora})]."""
    scene_chars = [c.strip().lower() for c in scene.get("characters", [])]
    return [(name, info) for name, info in sheet.items()
            if name.strip().lower() in scene_chars and info.get("lora")]


def needed_loras(scene: dict, sheet: dict) -> list[str]:
    return [info["lora"] for _, info in scene_lora_characters(scene, sheet)]


def warn_lora_sheet(sheet: dict):
    """Персонаж с lora_file без trigger_en: LoRA загрузится, но лицо почти не
    изменится — токен-триггер так и не попадёт в промпт кадра."""
    for name, info in sheet.items():
        if info.get("lora") and not info.get("trigger"):
            print(f"(внимание: у персонажа \u00ab{name}\u00bb есть lora_file, но не задан trigger_en — "
                  f"без триггер-слова в промпте LoRA слабо влияет на лицо)")


def describe_image_workflow(wf: dict):
    """Печатает модели и LoRA кадрового workflow. Мультяшный/аниме стиль при
    фотореалистичном bible всегда значит аниме-чекпоинт, чужую style-LoRA с
    силой > 0 или промпт, не дошедший до сэмплеера, — теперь источник виден
    в логе сразу, а не подбирается по картинке."""
    models = []
    for nid, n in wf.items():
        ct, inp = n.get("class_type", ""), n.get("inputs", {})
        if ct in ("CheckpointLoaderSimple", "CheckpointLoaderAdvanced", "CheckpointLoader"):
            models.append(f"чекпоинт {inp.get('ckpt_name', '?')} (нода {nid})")
        elif ct == "UNETLoader":
            models.append(f"UNET {inp.get('unet_name', '?')} (нода {nid})")
        elif ct == "CLIPLoader":
            models.append(f"CLIP {inp.get('clip_name', '?')} (нода {nid})")
    print("  Кадровый workflow: "
          + ("; ".join(models) if models else "загрузчики моделей не найдены"))
    reachable = _model_reachable(wf)
    for nid, n in sorted(find_lora_nodes(wf).items(),
                         key=lambda kv: _node_order_key(str(kv[0]))):
        inp = n.get("inputs", {})
        mark = "живая" if str(nid) in reachable else "НЕ в model-цепочке"
        print(f"  LoRA {inp.get('lora_name', '?')} "
              f"strength_model={inp.get('strength_model')} [{mark}] (нода {nid})")


def set_loras(wf: dict, scene: dict, sheet: dict, strength: float = 0.9):
    """Подставляет LoRA персонажей сцены в ноды LoraLoader image-workflow.

    Логика: сколько у сцены персонажей с lora_file в bible — столько ЖИВЫХ нод
    (подключённых к MODEL-цепочке сэмплера) задействуем по порядку, остальные
    обнуляем (strength 0), чтобы чужая LoRA из workflow не протекла в кадр.
    Отключённые от цепочки ноды пропускаем с предупреждением: ComfyUI их
    молча не исполняет, и LoRA в них не действует (частая причина «промптных» лиц)."""
    loras = find_lora_nodes(wf)
    if not loras:
        return []  # в workflow нет LoRA-нод — работаем как раньше

    reachable = _model_reachable(wf)
    live = [nid for nid in loras if nid in reachable]
    dead = [nid for nid in loras if nid not in reachable]
    if dead:
        ids = ", ".join(str(i) for i in sorted(dead, key=_node_order_key))
        if live:
            print(f"  (предупреждение: ноды LoraLoader {ids} НЕ подключены к MODEL-цепочке "
                  f"сэмплера — ComfyUI их молча пропускает, LoRA в них не действует)")
        else:
            print("  ВНИМАНИЕ: LoRA НЕ БУДЕТ ДЕЙСТВОВАТЬ — ни одна нода LoraLoader не "
                  "подключена к MODEL-цепочке сэмплера (картинка будет чисто промптной)!")
            print("  Исправление: в ComfyUI вставьте LoraLoader между Load Diffusion Model "
                  "(UNETLoader) и KSampler/BasicGuider — разорвите провод MODEL и соедините "
                  "через ноду. Затем Workflow -> Export (API) и перезапишите "
                  "image_workflow_api.json.")

    needed = needed_loras(scene, sheet)
    node_ids = sorted(live, key=_node_order_key)
    used = []
    for i, nid in enumerate(node_ids):
        inp = loras[nid]["inputs"]
        if i < len(needed):
            inp["lora_name"] = needed[i]
            if "strength_model" in inp: inp["strength_model"] = strength
            if "strength_clip" in inp: inp["strength_clip"] = strength
            used.append(f"{needed[i]} (нода {nid})")
        else:
            if "strength_model" in inp: inp["strength_model"] = 0.0
            if "strength_clip" in inp: inp["strength_clip"] = 0.0

    if len(needed) > len(node_ids):
        print(f"  (предупреждение: в сцене {len(needed)} персонажей с LoRA, "
              f"а подключённых к модели нод LoraLoader только {len(node_ids)} — "
              f"добавь ноды в workflow, часть лиц будет без LoRA)")
    return used


def normalize_layout(scene: dict, sheet: dict) -> dict[str, str]:
    """{имя_в_lower: left/center/right} для всех персонажей сцены.
    Сначала берём layout из сценария (валидатор уже проверил значения),
    затем авторасстановка: первый LoRA-персонаж слева, второй справа,
    третий в центре — так якорь и маски inpaint не спорят за одну зону."""
    chars = scene.get("characters", [])
    raw = scene.get("layout") or {}
    result, taken = {}, []
    for name in chars:
        key = name.strip().lower()
        for k, v in raw.items():
            if str(k).strip().lower() == key:
                pos = str(v).strip().lower()
                if pos in VALID_POSITIONS and pos not in taken:
                    result[key] = pos
                    taken.append(pos)
                break
    lora_names = [n for n, _ in scene_lora_characters(scene, sheet)]
    rest = lora_names + [c for c in chars if c.strip().lower() not in result]
    for name in rest:
        key = name.strip().lower()
        if key in result:
            continue
        for pos in POSITION_ROTATION:
            if pos not in taken:
                result[key] = pos
                taken.append(pos)
                break
        else:
            result[key] = "center"   # 4+ персонажей — зоны всё равно пересекаются
    return result


def bands_for(n_inpaint: int) -> dict[str, tuple[float, float]]:
    """Полосы кадра под маски inpaint: чем больше перерисовываемых персонажей,
    тем уже зоны, чтобы не задеть соседа (края масок ещё и растушёвываются)."""
    if n_inpaint <= 1:
        return {"left": (0.0, 0.55), "center": (0.2, 0.8), "right": (0.45, 1.0)}
    return {"left": (0.0, 0.45), "center": (0.22, 0.78), "right": (0.55, 1.0)}


# ---------- Патчи нод ----------

def set_steps(wf: dict, steps: int):
    """Ставит steps у сэмплеров видео. 20 — минимум из шаблона 5B; 30-40 дают
    заметно более чистые руки/лица (лишние конечности и «плывущее» лицо —
    типичный недосэмпл на 20 шагах). Применяется до wf_hash, поэтому кэш
    клипов инвалидируется сам."""
    done = 0
    for n in wf.values():
        if n.get("class_type") in ("KSampler", "KSamplerAdvanced") \
                and "steps" in n.get("inputs", {}):
            n["inputs"]["steps"] = steps
            done += 1
    if done:
        print(f"  steps -> {steps} ({done} сэмплер(ов) видео)")


def set_fps(wf: dict, fps: int):
    """Проставляет fps в нодах сохранения/сборки видео. Критично: если fps файла
    не совпадает с fps, под который считались кадры, видео ускоряется/замедляется."""
    patched = 0
    for n in wf.values():
        ct = n.get("class_type", "")
        inp = n.get("inputs", {})
        if ct in ("SaveVideo", "VHS_VideoCombine", "CreateVideo", "SaveAnimatedWEBP",
                  "SaveWEBM", "VideoCombine"):
            for key in ("frame_rate", "fps"):
                if key in inp:
                    inp[key] = fps
                    patched += 1
    return patched


def set_size(wf: dict, width: int, height: int, frames: int | None):
    """Проставляет размер/кадры в известных нодах (пустой латент / wan-латент)."""
    for n in wf.values():
        inp = n.get("inputs", {})
        ct = n.get("class_type", "")
        if ct in ("EmptyLatentImage", "EmptyHunyuanLatentVideo", "WanImageToVideo",
                  "EmptyMochiLatentVideo", "EmptyLTXVLatentVideo", "Wan22ImageToVideoLatent"):
            if "width" in inp: inp["width"] = width
            if "height" in inp: inp["height"] = height
            if frames is None:
                continue
            for key in ("length", "num_frames"):
                if key in inp:
                    inp[key] = frames


def _latent_uses_image(wf: dict) -> bool | None:
    """True — латент сэмплера рождается из картинки (WanImageToVideo/VAEEncode);
    False — из пустого латента (кадр не вшит в видео даже при подключённом
    LoadImage); None — не удалось проследить цепочку."""
    sid = _find_sampler_with_latent(wf)
    if sid is None:
        return None
    ref = wf[sid]["inputs"].get("latent_image")
    seen = set()
    while isinstance(ref, list) and ref:
        nid = str(ref[0])
        if nid in seen or nid not in wf:
            return None
        seen.add(nid)
        ct = wf[nid].get("class_type", "")
        if "ToVideo" in ct or ct == "VAEEncode":
            return True
        if ct.startswith("Empty"):   # EmptyLatentImage / EmptyHypersphere (Wan T2V) и т.п.
            return False
        ref = next((v for v in wf[nid].get("inputs", {}).values()
                    if isinstance(v, list) and v), None)
    return None


def _traces_to(wf: dict, ref, target_id: str) -> bool:
    """Достижима ли нода target_id, если идти по проводам от ref (['id', slot])."""
    seen = set()
    while isinstance(ref, list) and ref:
        nid = str(ref[0])
        if nid == target_id:
            return True
        if nid in seen or nid not in wf:
            return False
        seen.add(nid)
        ref = next((v for v in wf[nid].get("inputs", {}).values()
                    if isinstance(v, list) and v), None)
    return False


def _i2v_carriers(wf: dict) -> list[str]:
    """Ноды *ToVideo с ПОДКЛЮЧЁННЫМ входом start_image (носители кадра I2V)."""
    return [nid for nid, n in wf.items()
            if "ToVideo" in n.get("class_type", "")
            and isinstance(n.get("inputs", {}).get("start_image"), list)
            and n["inputs"]["start_image"]]


# Носители, отдающие ТОЛЬКО латент: Wan22ImageToVideoLatent (родная схема
# TI2V-5B) вшивает стартовый кадр в начальный латент и НЕ имеет выходов
# positive/negative — conditioning в штатном шаблоне 5B идёт в сэмплер
# напрямую от CLIPTextEncode, и это НЕ ошибка разводки.
LATENT_ONLY_CARRIERS = {"Wan22ImageToVideoLatent"}


def _carrier_passes_conditioning(wf: dict, cid: str) -> bool:
    """True — носитель транслирует conditioning (выходы positive/negative), как
    WanImageToVideo у Wan 2.1 / Wan 2.2 A14B; False — носитель отдаёт только
    латент (Wan22ImageToVideoLatent, родная схема TI2V-5B)."""
    return wf[cid].get("class_type", "") not in LATENT_ONLY_CARRIERS


def check_i2v_chain(wf: dict) -> list[str]:
    """Структурная проверка I2V-цепочки видео-workflow: стартовый кадр должен
    дойти до сэмплера через ноду-носитель. Две штатные схемы:
      1) WanImageToVideo (Wan 2.1 / Wan 2.2 A14B): кадр живёт в conditioning
         ноды — positive/negative/latent сэмплера обязаны быть её выходами;
      2) Wan22ImageToVideoLatent (родная схема TI2V-5B): носитель отдаёт только
         латент, кадр вшит в начальный латент, а conditioning идёт напрямую от
         CLIPTextEncode — это НЕ ошибка.
    Возвращает список проблем (пустой = разводка правильная). Вызывается при
    старте: ComfyUI в API-формате молча рендерит чистый T2V при любой дырке."""
    problems = []
    carriers = _i2v_carriers(wf)
    if not carriers:
        if any("ToVideo" in n.get("class_type", "") for n in wf.values()):
            problems.append("нода WanImageToVideo есть, но её вход start_image ни к "
                            "чему не подключён — кадр не войдёт в conditioning, "
                            "видео будет чистым T2V")
        elif _latent_uses_image(wf) is True:
            problems.append("латент из VAEEncode без ноды WanImageToVideo: при denoise 1.0 "
                            "картинка разрушится шумом; для Wan кадр нужно подавать через "
                            "WanImageToVideo (LoadImage -> start_image)")
        else:
            problems.append("в workflow нет WanImageToVideo с подключённым start_image — "
                            "видео будет чистым T2V по текстовому промпту")
        return problems

    cid = carriers[0]
    loads = [nid for nid, n in wf.items() if n.get("class_type") == "LoadImage"]
    if not loads or not any(_traces_to(wf, wf[cid]["inputs"]["start_image"], l)
                            for l in loads):
        problems.append(f"вход start_image ноды-носителя ({cid}) не получает "
                        "картинку из LoadImage — подключите LoadImage -> start_image")
    if not (isinstance(wf[cid]["inputs"].get("vae"), list) and wf[cid]["inputs"]["vae"]):
        problems.append(f"у ноды-носителя ({cid}) не подключён вход vae — "
                        "без VAE кадр нельзя закодировать в латент")

    sid = _find_sampler_with_latent(wf)
    if sid is None:
        problems.append("не найден сэмплер со входом latent_image — проверьте разводку")
        return problems
    if _carrier_passes_conditioning(wf, cid):
        # Схема WanImageToVideo (Wan 2.1 / Wan 2.2 A14B): conditioning обязан
        # проходить через ноду-носитель — в её conditioning живёт кадр.
        for key in ("positive", "negative"):
            ref = wf[sid]["inputs"].get(key)
            if isinstance(ref, list) and ref and not _traces_to(wf, ref, cid):
                src = wf.get(str(ref[0]), {}).get("class_type", "?")
                tail = ("" if key == "positive" else
                        " (не критично при cfg=1.0, но в штатном шаблоне негатив тоже "
                        "идёт через ноду)")
                problems.append(f"вход {key} сэмплера подключён НАПРЯМУЮ к {src}, МИМО "
                                f"WanImageToVideo ({cid}): кадр живёт в conditioning этой "
                                f"ноды{tail}")
        lat = _latent_uses_image(wf)
        if lat is False:
            problems.append("latent_image сэмплера берётся из пустого латента — подключите "
                            f"его к выходу latent ноды WanImageToVideo ({cid})")
        elif lat is None:
            problems.append("не удалось проследить вход latent_image сэмплера — вручную "
                            "проверьте, что он идёт от выхода latent ноды WanImageToVideo")
    else:
        # Схема Wan22ImageToVideoLatent (родная TI2V-5B): conditioning идёт в
        # сэмплер НАПРЯМУЮ от CLIPTextEncode — это норма. Кадр доставляется
        # начальным латентом, поэтому проверяем только его путь от носителя.
        lat_ref = wf[sid]["inputs"].get("latent_image")
        if not (isinstance(lat_ref, list) and lat_ref
                and _traces_to(wf, lat_ref, cid)):
            problems.append(f"latent_image сэмплера не приходит от ноды "
                            f"Wan22ImageToVideoLatent ({cid}) — подключите её выход "
                            f"latent к latent_image сэмплера, иначе стартовый кадр "
                            "не попадёт в видео")
    return problems


def report_video_sampler(wf: dict):
    """Печатает настройки сэмплера видео и ругается на значения, дающие
    «двоение»/кашу движения на Wan 2.2 TI2V-5B. Штатный шаблон ComfyUI:
    steps=20, cfg=1.0, uni_pc/simple, shift=8.0, denoise=1.0."""
    for nid, n in wf.items():
        ct = n.get("class_type", "")
        if ct in ("KSampler", "KSamplerAdvanced"):
            inp = n.get("inputs", {})
            cfg, steps, den = inp.get("cfg"), inp.get("steps"), inp.get("denoise")
            print(f"  сэмплер ({nid}): steps={steps}, cfg={cfg}, "
                  f"{inp.get('sampler_name', '?')}/{inp.get('scheduler', '?')}, "
                  f"denoise={den}")
            if isinstance(cfg, (int, float)) and cfg > 2:
                print("  ВНИМАНИЕ: cfg>2 на Wan 2.2 TI2V-5B даёт пересатурацию, двоение "
                      "рук и рваное движение — штатный шаблон 5B использует cfg=1.0 "
                      "(негатив при cfg=1 всё равно не влияет).")
            if isinstance(den, (int, float)) and den < 1.0:
                print("  ВНИМАНИЕ: denoise<1.0 при I2V оставляет часть пустого латента — "
                      "изображение будет искажаться; поставьте denoise=1.0.")
            if isinstance(steps, int) and steps < 25:
                print("  совет: steps=20-24 — минимум шаблона; руки и лица заметно чище "
                      "на 30-40 (--steps 30), рендер дольше ~1.5 раза.")
            break
    for nid, n in wf.items():
        if n.get("class_type") == "ModelSamplingSD3":
            sh = n.get("inputs", {}).get("shift")
            print(f"  shift (ModelSamplingSD3, нода {nid}): {sh}")
            if isinstance(sh, (int, float)) and not (6 <= sh <= 10):
                print("  ВНИМАНИЕ: для Wan 2.2 TI2V-5B штатный shift=8.0 — сильные "
                      "отклонения ломают ритм движения.")
            break


def set_start_image(wf: dict, image_name: str) -> str | None:
    """Подсовывает стартовый кадр в ноду LoadImage (для I2V). Возвращает id ноды.

    Молчать нельзя: если LoadImage отсутствует в workflow, не подключён к цепочке
    сэмплера или латент берётся из EmptyLatentImage — ComfyUI рендерит ЧИСТЫЙ T2V
    без единой ошибки, и персонажи в видео не совпадают с Flux-кадрами (LoRA)."""
    loads = [nid for nid, n in wf.items() if n.get("class_type") == "LoadImage"]
    if not loads:
        print("  ВНИМАНИЕ: в видео-workflow нет ноды LoadImage — стартовый кадр "
              "ИГНОРИРУЕТСЯ, видео будет чистым T2V по текстовому промпту "
              "(персонажи в видео не совпадут с кадрами)!")
        print("  Исправление: нужен I2V-вариант Wan-воркфлоу (LoadImage -> "
              "WanImageToVideo -> сэмплер); переэкспортируйте его в workflow_api.json.")
        return None
    carriers = _i2v_carriers(wf)
    if len(loads) > 1 and carriers:
        # несколько LoadImage: подставляем кадр в тот, что реально питает
        # start_image ноды ToVideo, а не в случайный первый попавшийся
        fed = [l for l in loads
               if _traces_to(wf, wf[carriers[0]]["inputs"]["start_image"], l)]
        if fed:
            loads = fed + [l for l in loads if l not in fed]
    nid = loads[0]
    wf[nid]["inputs"]["image"] = image_name
    outs = [oid for oid, n in wf.items()
            if any(k in n.get("class_type", "").lower()
                   for k in ("save", "preview", "videocombine", "output"))]
    if outs and nid not in _backward(wf, outs):
        print(f"  ВНИМАНИЕ: нода LoadImage ({nid}) есть, но НЕ подключена к цепочке "
              f"сэмплера — ComfyUI её молча пропускает, видео будет чистым T2V!")
        print("  Исправление: подключите LoadImage -> WanImageToVideo (вход image), "
              "а positive/negative сэмплера — к выходам WanImageToVideo; "
              "затем Export (API) -> workflow_api.json.")
        return None
    lat = _latent_uses_image(wf)
    if lat is False:
        print(f"  ВНИМАНИЕ: латент сэмплера берётся из пустого латента — стартовый кадр "
              f"не вшит в видео даже при подключённом LoadImage ({nid})!")
        print("  Исправление: вход latent_image сэмплера подключите к выходу latent "
              "ноды WanImageToVideo (или VAEEncode кадра), затем Export (API).")
        return None
    return nid


def extract_last_frame(clip: Path, out_png: Path):
    """Последний кадр клипа -> PNG. Используется как стартовый кадр следующего
    чанка (I2V-сшивка, чтобы движение сцены не 'прыгало' на стыке)."""
    out_png.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-sseof", "-0.05", "-i", str(clip),
         "-update", "1", "-frames:v", "1", str(out_png)],
        check=True, capture_output=True)
    if not out_png.exists():
        raise RuntimeError(f"ffmpeg не извлёк последний кадр из {clip}")


# ---------- Мульти-LoRA: inpaint-проходы по маскам ----------

def make_band_mask(out_png: Path, w: int, h: int, band: tuple[float, float]):
    """Маска-полоса: белая вертикальная зона персонажа (её перерисуем),
    чёрный остальной кадр (останется без изменений). Края растушёваны,
    чтобы inpaint бесшовно сросся с сохранившейся частью."""
    if not PIL_OK:
        raise RuntimeError("для масок нужен pillow: pip install pillow")
    img = PILImage.new("L", (w, h), 0)
    x0, x1 = int(w * band[0]), int(w * band[1])
    img.paste(255, (x0, 0, x1, h))
    img = img.filter(PILImageFilter.GaussianBlur(max(6, int(w * 0.02))))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_png)


def _find_sampler_with_latent(wf: dict) -> str | None:
    """Сэмплер со входом latent_image (KSampler / KSamplerAdvanced / SamplerCustom)."""
    for nid, n in wf.items():
        if "Sampler" in n.get("class_type", "") and "latent_image" in n.get("inputs", {}):
            return nid
    return None


def can_derive_inpaint(wf: dict) -> tuple[bool, str]:
    """Можно ли из txt2img-workflow собрать inpaint-вариант."""
    if _find_sampler_with_latent(wf) is None:
        return False, "нет сэмплера со входом latent_image (SamplerCustomAdvanced не поддержан)"
    if not (find_nodes(wf, "VAELoader") or find_nodes(wf, "VAEEncode")):
        return False, "нет VAELoader/VAEEncode — неоткуда взять VAE"
    return True, ""


def _unique_id(wf: dict, base: str) -> str:
    nid = base
    while nid in wf:
        nid += "_"
    return nid


def derive_inpaint_wf(image_wf: dict, base_image: str, mask_image: str,
                      denoise: float) -> dict:
    """Превращает ваш txt2img Flux-workflow в inpaint-вариант:
    LoadImage(кадр) -> VAEEncode -> SetLatentNoiseMask(маска) -> сэмплер,
    модель — через DifferentialDiffusion (мягче швы). Имена моделей/CLIP/VAE
    и настройки сэмплера наследуются от вашего workflow — отдельный шаблон
    на ферме не нужен."""
    wf = json.loads(json.dumps(image_wf))
    sampler = _find_sampler_with_latent(wf)
    if sampler is None:
        raise RuntimeError("в image-workflow нет сэмплера со входом latent_image")
    sinp = wf[sampler]["inputs"]

    vae_ref = None
    vae_loaders = find_nodes(wf, "VAELoader")
    if vae_loaders:
        vae_ref = [sorted(vae_loaders, key=_node_order_key)[0], 0]
    else:
        for n in wf.values():
            if n.get("class_type") == "VAEDecode":
                vae_ref = n.get("inputs", {}).get("vae")
                break
    if not vae_ref:
        raise RuntimeError("не найден VAELoader и не удалось взять VAE от VAEDecode")

    model_ref = sinp.get("model")
    id_base = _unique_id(wf, "gv_base_img")
    id_mask_load = _unique_id(wf, "gv_mask_img")
    id_mask = _unique_id(wf, "gv_mask")
    id_enc = _unique_id(wf, "gv_vae_enc")
    id_setmask = _unique_id(wf, "gv_set_mask")
    id_dd = _unique_id(wf, "gv_diff_diff")

    wf[id_base] = {"class_type": "LoadImage", "inputs": {"image": base_image}}
    wf[id_enc] = {"class_type": "VAEEncode",
                  "inputs": {"pixels": [id_base, 0], "vae": vae_ref}}
    wf[id_mask_load] = {"class_type": "LoadImage", "inputs": {"image": mask_image}}
    wf[id_mask] = {"class_type": "ImageToMask",
                   "inputs": {"image": [id_mask_load, 0], "channel": "red"}}
    wf[id_setmask] = {"class_type": "SetLatentNoiseMask",
                      "inputs": {"samples": [id_enc, 0], "mask": [id_mask, 0]}}
    wf[id_dd] = {"class_type": "DifferentialDiffusion", "inputs": {"model": model_ref}}

    sinp["latent_image"] = [id_setmask, 0]
    if isinstance(model_ref, list):
        sinp["model"] = [id_dd, 0]
    sinp["denoise"] = denoise
    return wf


# ---------- Этап 1: стартовый кадр (Flux) ----------

def _patch_empty_latent(wf: dict, frame_w: int, frame_h: int):
    """Кадр генерируем в нативном разрешении кадра (704x1280 по умолчанию) —
    при мелком размере лица получаются «манекенами»."""
    for n in wf.values():
        inp = n.get("inputs", {})
        if n.get("class_type") in ("EmptyLatentImage", "EmptySD3LatentImage"):
            if "width" in inp:
                inp["width"] = frame_w
            if "height" in inp:
                inp["height"] = frame_h


def _fetch_image(history: dict, frames_dir: Path, prefix: str, target: Path,
                 scene_num: int, err: str):
    """Скачивает первую картинку из результата ComfyUI и кладёт её в target."""
    files = collect_outputs(history, frames_dir, prefix)
    images = [f for f in files if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
    if not images:
        raise RuntimeError(f"Сцена {scene_num}: {err}")
    os.replace(images[0], target)


def generate_start_frame(image_wf: dict, iw_hash: str, prompt: str, negative: str,
                         frames_dir: Path, scene_num: int, frame_w: int, frame_h: int,
                         scene: dict, sheet: dict, style: str, strength: float,
                         force: bool, max_wait: int, multi_mode: str = "chain",
                         inpaint_denoise: float = 1.0, prefix: str | None = None) -> Path:
    """Стартовый кадр сцены. Одиночный LoRA-персонаж — один проход Flux (как раньше).
    Сцены с 2+ LoRA-персонажами в режиме inpaint рендерятся ПО-ПРОХОДНО:
      1) композиция с LoRA ТОЛЬКО якорного (первого) персонажа, остальные —
         текстовым описанием и позициями layout;
      2) для каждого следующего персонажа — inpaint его зоны (маска-полоса)
         с LoRA ТОЛЬКО этого персонажа.
    В каждом проходе активна ровно одна LoRA — «усреднённое лицо» невозможно.
    prefix — база имён файлов (по умолчанию scene_NN; для шотов scene_NN_sSI)."""
    pfx = prefix or f"scene_{scene_num:02d}"
    target = frames_dir / f"{pfx}.png"

    lora_chars = scene_lora_characters(scene, sheet)
    use_multi = (multi_mode == "inpaint" and len(lora_chars) >= 2)
    if use_multi and not PIL_OK:
        print("  (предупреждение: не установлен pillow — `pip install pillow`; "
              "мульти-LoRA inpaint недоступен, рендерю по-старому)")
        use_multi = False
    if use_multi:
        ok, why = can_derive_inpaint(image_wf)
        if not ok:
            print(f"  (предупреждение: двухпроходный режим недоступен — {why}; "
                  "рендерю по-старому)")
            use_multi = False

    if not use_multi:
        key = stable_hash(prompt, negative, frame_w, frame_h, strength,
                          ",".join(needed_loras(scene, sheet)), iw_hash)
        if cache_ok(target, key, force):
            print(f"  кадр сцены {scene_num}: из кэша (промпт не менялся)")
            return target
        wf = json.loads(json.dumps(image_wf))
        pos_nid = set_prompt(wf, prompt)
        set_negative(wf, negative, protect={pos_nid})
        set_random_seed(wf)
        used = set_loras(wf, scene, sheet, strength)
        if used:
            print(f"  LoRA: {', '.join(used)}")
        _patch_empty_latent(wf, frame_w, frame_h)
        pid = queue_prompt(wf)
        history = wait_done(pid, max_wait=max_wait)
        _fetch_image(history, frames_dir, pfx, target,
                     scene_num, "Flux не вернул картинку")
        save_meta(target, key)
        print(f"  -> кадр: {target.name}")
        return target

    # --- двухпроходный путь: в каждом проходе ровно одна LoRA ---
    anchor_name, anchor_info = lora_chars[0]
    others = lora_chars[1:]
    layout = normalize_layout(scene, sheet)
    bands = bands_for(len(others))
    compose_prompt = build_compose_prompt(scene, style, sheet, anchor_name, layout)
    print(f"  LoRA-персонажей: {len(lora_chars)} -> рендер по проходам "
          f"(якорь: {anchor_name}; inpaint: {', '.join(n for n, _ in others)})")

    # ключ финального кадра учитывает всё, что влияет на любой проход
    pass_desc = []
    for cname, cinfo in others:
        pos = layout.get(cname.strip().lower(), "center")
        pass_desc.append([build_inpaint_prompt(scene, style, sheet, cname, pos),
                          cinfo["lora"], list(bands[pos]), inpaint_denoise])
    final_key = stable_hash("multi", compose_prompt, negative, frame_w, frame_h,
                            strength, json.dumps(pass_desc, ensure_ascii=False), iw_hash)
    if cache_ok(target, final_key, force):
        print(f"  кадр сцены {scene_num}: из кэша (мульти-LoRA, настройки не менялись)")
        return target

    # проход 1: композиция с LoRA якоря
    base_target = frames_dir / f"{pfx}_base.png"
    base_key = stable_hash("compose", compose_prompt, negative, frame_w, frame_h,
                           strength, anchor_info["lora"], iw_hash)
    if cache_ok(base_target, base_key, force):
        print(f"  композиция: из кэша ({base_target.name})")
    else:
        print(f"  композиция: LoRA только {anchor_info['lora']}")
        wf = json.loads(json.dumps(image_wf))
        pos_nid = set_prompt(wf, compose_prompt)
        set_negative(wf, negative, protect={pos_nid})
        set_random_seed(wf)
        set_loras(wf, {"characters": [anchor_name]}, sheet, strength)
        _patch_empty_latent(wf, frame_w, frame_h)
        pid = queue_prompt(wf)
        history = wait_done(pid, max_wait=max_wait)
        _fetch_image(history, frames_dir, f"{pfx}_base", base_target,
                     scene_num, "композиция — Flux не вернул картинку")
        save_meta(base_target, base_key)
        print(f"  -> {base_target.name}")

    # проходы 2..N: по одному inpaint на каждого следующего персонажа
    current = base_target
    for i, (cname, cinfo) in enumerate(others, 1):
        pos = layout.get(cname.strip().lower(), "center")
        iprompt = build_inpaint_prompt(scene, style, sheet, cname, pos)
        pass_target = frames_dir / f"{pfx}_p{i}.png"
        pkey = stable_hash("inpaint", iprompt, negative, cinfo["lora"], list(bands[pos]),
                           inpaint_denoise, strength, iw_hash, file_hash(current))
        if cache_ok(pass_target, pkey, force):
            print(f"  inpaint {cname}: из кэша ({pass_target.name})")
        else:
            print(f"  inpaint {cname} ({pos}): LoRA {cinfo['lora']}, denoise {inpaint_denoise}")
            base_name = upload_image(current)
            mask_png = frames_dir / f"{pfx}_mask{i}.png"
            make_band_mask(mask_png, frame_w, frame_h, bands[pos])
            mask_name = upload_image(mask_png)
            wf = derive_inpaint_wf(image_wf, base_name, mask_name, inpaint_denoise)
            pos_nid = set_prompt(wf, iprompt)
            set_negative(wf, negative, protect={pos_nid})
            set_random_seed(wf)
            set_loras(wf, {"characters": [cname]}, sheet, strength)
            pid = queue_prompt(wf)
            history = wait_done(pid, max_wait=max_wait)
            _fetch_image(history, frames_dir, f"{pfx}_p{i}", pass_target,
                         scene_num, f"inpaint {cname} — ComfyUI не вернул картинку")
            save_meta(pass_target, pkey)
            print(f"  -> {pass_target.name}")
        current = pass_target

    shutil.copyfile(current, target)
    save_meta(target, final_key)
    print(f"  -> кадр: {target.name}")
    return target


# ---------- Этап 2: сцена = шоты (раскадровка) или чанки с I2V-сшивкой ----------

def _render_clip(base_wf: dict, prompt: str, negative: str, n_frames: int,
                 start_name: str | None, target: Path, ckey: str, args, n: int,
                 tag: str, s: dict, check_prompt: bool) -> None:
    """Одна I2V-генерация (чанк или шот): копия workflow, промпты, размер, fps,
    стартовый кадр, запуск и забор результата. target.stem — префикс файлов
    ComfyUI. Общая для обоих режимов render_scene."""
    print(f"  {tag}: {n_frames} кадров (~{n_frames / args.fps:.1f} c)")
    print(f"  промпт движения: {prompt[:150]}...")
    wf = json.loads(json.dumps(base_wf))  # глубокая копия
    patched = set_prompt(wf, prompt)
    set_negative(wf, negative, protect={patched})
    set_random_seed(wf)
    set_fps(wf, args.fps)
    if start_name:
        sid = set_start_image(wf, start_name)
        if sid:
            print(f"  стартовый кадр -> нода LoadImage {sid} (I2V)")
    set_size(wf, args.width, args.height, n_frames)
    if check_prompt:
        vp = s.get("visual_prompt", "")[:20]
        if vp and vp not in json.dumps(wf, ensure_ascii=False):
            raise RuntimeError("Промпт сцены не попал в workflow — пришлите workflow_api.json разработчику")
    print(f"  промпт подставлен в ноду {patched}, {args.width}x{args.height}")
    pid = queue_prompt(wf)
    history = wait_done(pid, max_wait=args.max_wait)
    files = collect_outputs(history, target.parent, target.stem)
    vids = [f for f in files if f.suffix.lower() in (".mp4", ".webm", ".mov")]
    if not vids:
        raise RuntimeError(f"{tag}: ComfyUI не вернул видео. Проверьте workflow.")
    os.replace(vids[0], target)
    save_meta(target, ckey)
    print(f"  -> {target.name}")


def render_scene(s: dict, n: int, chunks: list[int], motion_prompt: str, negative: str,
                 base_wf: dict, wf_hash: str, image_wf: dict | None, iw_hash: str,
                 img_prompt: str | None, sheet: dict, style: str, args, clips_dir: Path,
                 frames_dir: Path, shots: list | None = None) -> Path:
    """Рендерит сцену и сшивает в scene_NN.mp4. Каждый кусок и сцена целиком
    кэшируются по содержимому. shots — раскадровка (список dict из plan_framing):
    каждый шот — СВЕЖИЙ кадр Flux со своим планом камеры + одна I2V-генерация,
    переходы = монтажные склейки (дрейф I2V-сшивки не накапливается).
    shots=None — прежний путь: длинные чанки, сшитые через последний кадр."""
    scene_target = clips_dir / f"scene_{n:02d}.mp4"
    lora_key = ",".join(needed_loras(s, sheet))
    if shots:
        scene_key = stable_hash("shots", json.dumps(shots, ensure_ascii=False),
                                negative, args.width, args.height, args.fps,
                                args.lora_strength, lora_key, wf_hash)
    else:
        scene_key = stable_hash(motion_prompt, negative, args.width, args.height,
                                chunks, args.fps, args.lora_strength, lora_key, wf_hash)
    if cache_ok(scene_target, scene_key, args.force):
        print(f"  сцена {n}: уже отрендерена (кэш актуален)")
        return scene_target

    if shots:
        print(f"  раскадровка: {len(shots)} шот(ов): "
              + " -> ".join(sh["kind"] for sh in shots))
        piece_paths, checked = [], False
        for si, sh in enumerate(shots):
            sprefix = make_frame_prefix(n, si)
            piece_target = clips_dir / f"{sprefix}.mp4"
            fprompt = build_shot_frame_prompt(s, sh, style, sheet) if image_wf else None
            mprompt = build_shot_motion_prompt(s, sh, style, sheet,
                                               with_appearance=args.motion_with_appearance)
            start_path = None
            if image_wf and fprompt:
                print(f"  шот {si + 1}/{len(shots)} [{sh['kind']}]: "
                      f"промпт кадра: {fprompt[:130]}...")
                start_path = generate_start_frame(
                    image_wf, iw_hash, fprompt, negative, frames_dir, n,
                    args.frame_width, args.frame_height, _shot_scene(s, sh),
                    sheet, style, args.lora_strength, args.force, args.max_wait,
                    args.multi_lora, args.inpaint_denoise, prefix=sprefix)
            start_name = upload_image(start_path) if start_path else None
            start_hash = file_hash(start_path) if start_path else ""
            ckey = stable_hash(mprompt, negative, args.width, args.height, sh["frames"],
                               args.fps, args.lora_strength, lora_key, wf_hash,
                               start_hash, sprefix)
            if cache_ok(piece_target, ckey, args.force):
                print(f"  шот {si + 1}/{len(shots)}: клип из кэша")
            else:
                _render_clip(base_wf, mprompt, negative, sh["frames"], start_name,
                             piece_target, ckey, args, n,
                             f"шот {si + 1}/{len(shots)} [{sh['kind']}]",
                             s, check_prompt=not checked)
                checked = True
            piece_paths.append(piece_target)
        concat(piece_paths, scene_target)
        save_meta(scene_target, scene_key, {"shots": [sh["kind"] for sh in shots]})
        print(f"  -> {scene_target}")
        return scene_target

    # --- прежний путь: стартовый кадр (только для первого чанка) ---
    start_path = None
    if image_wf and img_prompt:
        print(f"  промпт кадра: {img_prompt[:150]}...")
        start_path = generate_start_frame(image_wf, iw_hash, img_prompt, negative,
                                          frames_dir, n, args.frame_width, args.frame_height,
                                          s, sheet, style, args.lora_strength,
                                          args.force, args.max_wait,
                                          args.multi_lora, args.inpaint_denoise)
    start_name = upload_image(start_path) if start_path else None
    start_hash = file_hash(start_path) if start_path else ""

    chunk_paths = []
    for ci, n_frames in enumerate(chunks):
        chunk_target = clips_dir / f"scene_{n:02d}_c{ci:02d}.mp4"
        ckey = stable_hash(motion_prompt, negative, args.width, args.height, n_frames,
                           args.fps, args.lora_strength, lora_key, wf_hash, start_hash)
        if cache_ok(chunk_target, ckey, args.force):
            print(f"  чанк {ci + 1}/{len(chunks)}: из кэша")
        else:
            _render_clip(base_wf, motion_prompt, negative, n_frames, start_name,
                         chunk_target, ckey, args, n,
                         f"чанк {ci + 1}/{len(chunks)}", s, check_prompt=(ci == 0))
        chunk_paths.append(chunk_target)

        # I2V-сшивка: последний кадр этого чанка -> старт следующего
        if ci < len(chunks) - 1:
            last_png = frames_dir / f"scene_{n:02d}_c{ci:02d}_last.png"
            extract_last_frame(chunk_target, last_png)
            start_name = upload_image(last_png)
            start_hash = file_hash(last_png)

    # --- склейка чанков сцены ---
    concat(chunk_paths, scene_target)
    save_meta(scene_target, scene_key, {"chunks": chunks})
    print(f"  -> {scene_target}")
    return scene_target


def concat(clips: list[Path], out_path: Path):
    """Склейка клипов ffmpeg'ом (concat demuxer + перекодирование: у чанков может
    отличаться метаданные потока, а надёжность стыков важнее пары секунд CPU)."""
    lst = out_path.parent / "_concat.txt"
    lst.write_text("".join(f"file '{c.resolve().as_posix()}'\n" for c in clips), encoding="utf-8")
    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", str(out_path)
    ], check=True)
    lst.unlink()


# ---------- Main ----------

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--episode", required=True, help="путь к ep001.json из сценарного контура")
    p.add_argument("--workflow", required=True, help="workflow_api.json Wan 2.2 TI2V-5B (Export API из ComfyUI)")
    p.add_argument("--bible", default=None, help="путь к story_bible.json — стиль и внешность персонажей (рекомендуется!)")
    p.add_argument("--image-workflow", default=None,
                   help="image_workflow_api.json для стартовых кадров (Flux). Если указан — двухэтапный режим I2V")
    p.add_argument("--scenes", default=None, help="какие сцены рендерить, напр. 1-3 или 5 (по умолчанию все)")
    p.add_argument("--shot-plan", default=None,
                   help="JSON-файл посценного плана шотов из монтажного редактора: "
                        "{'scene_number': {'shots': [{'kind','frames','subject'}, ...]}}. "
                        "Суммы кадров приводятся к контракту timing_core (сумма = чанкам сцены), "
                        "поэтому аудио-синхрон не ломается. Перекрывает автораскадровку для указанных сцен")
    p.add_argument("--width", type=int, default=704, help="ширина видео (704 = нативный 720P Wan 2.2 вертикали)")
    p.add_argument("--height", type=int, default=1280, help="высота видео")
    p.add_argument("--frame-width", type=int, default=704, help="ширина стартового кадра Flux")
    p.add_argument("--frame-height", type=int, default=1280, help="высота стартового кадра Flux")
    p.add_argument("--frames", type=int, default=81,
                   help="кадров на сцену БЕЗ timing.json (81 \u2248 3.4 c при 24 fps); округляется до 4n+1")
    p.add_argument("--timing", default=None,
                   help="timing.json из generate_audio.py --timing-only — длина сцен подгоняется под реплики")
    p.add_argument("--fps", type=int, default=tc.FPS_DEFAULT,
                   help="fps видео (Wan 2.2 TI2V-5B = 24 fps); при --timing берётся из timing.json")
    p.add_argument("--steps", type=int, default=None,
                   help="переопределить steps сэмплера видео: 30-40 дают заметно чистые "
                        "руки/лица против 20 из шаблона (рендер дольше в ~1.5 раза)")
    p.add_argument("--no-shots", dest="shots", action="store_false",
                   help="отключить раскадровку (шоты 2-5 c с разными планами камеры) — "
                        "рендер как раньше: длинные чанки с I2V-сшивкой через последний кадр")
    p.add_argument("--lora-strength", type=float, default=0.9,
                   help="strength LoRA в стартовых кадрах (гайд рекомендует 0.9)")
    p.add_argument("--multi-lora", choices=("inpaint", "chain"), default="inpaint",
                   help="сцены с 2+ LoRA-персонажами: inpaint = по проходу на персонажа "
                        "(без слияния лиц, по умолчанию), chain = все LoRA разом (по-старому)")
    p.add_argument("--motion-with-appearance", action="store_true",
                   help="подставлять appearance_en в промпт движения (старое поведение; "
                        "в I2V внешность уже в кадре, и её повтор заставляет Wan "
                        "морфить/двоить персонажа)")
    p.add_argument("--inpaint-denoise", type=float, default=1.0,
                   help="denoise inpaint-проходов мульти-LoRA: 1.0 (по умолчанию) — "
                        "зона перерисовывается с нуля и НОВЫЙ персонаж гарантированно "
                        "появляется; 0.8-0.9 — только уточнить уже стоящего там персонажа")
    p.add_argument("--force", action="store_true",
                   help="игнорировать кэш кадров/клипов и перерендерить всё")
    p.add_argument("--max-wait", type=int, default=1800,
                   help="лимит ожидания одного чанка/кадра, сек (по умолчанию 30 мин)")
    p.add_argument("--out", default="output")
    args = p.parse_args()

    style, negative, sheet = load_visual_config(args.bible)
    if not args.bible:
        print("ВНИМАНИЕ: запуск без --bible, используются стандартные стиль/негатив")
    else:
        print(f"Стиль и персонажи загружены из {args.bible} (персонажей с паспортами: {len(sheet)})")
        warn_lora_sheet(sheet)

    ep = json.loads(Path(args.episode).read_text(encoding="utf-8"))
    base_wf = load_workflow(args.workflow)
    if args.steps:
        set_steps(base_wf, args.steps)
    wf_hash = stable_hash(json.dumps(base_wf, sort_keys=True, ensure_ascii=False))
    image_wf = load_workflow(args.image_workflow) if args.image_workflow else None
    if image_wf:
        describe_image_workflow(image_wf)
    iw_hash = stable_hash(json.dumps(image_wf, sort_keys=True, ensure_ascii=False)) if image_wf else ""
    out_dir = Path(args.out)
    clips_dir = out_dir / "clips"
    frames_dir = out_dir / "frames"
    clips_dir.mkdir(parents=True, exist_ok=True)
    frames_dir.mkdir(parents=True, exist_ok=True)
    i2v_ok = True
    if image_wf:
        problems = check_i2v_chain(base_wf)
        i2v_ok = not problems
        if problems:
            carriers = _i2v_carriers(base_wf)
            native5b = bool(carriers) and not _carrier_passes_conditioning(
                base_wf, carriers[0])
            print("\nВНИМАНИЕ: I2V-цепочка видео-workflow сломана — стартовые кадры НЕ "
                  "попадут в видео, рендер выродится в чистый T2V (персонажи будут "
                  "отличаться от Flux-кадров). Проблемы разводки:")
            for pr in problems:
                print(f"  - {pr}")
            print("  Исправьте разводку в ComfyUI и сделайте Export (API) заново -> "
                  "workflow_api.json. Правильная цепочка:")
            if native5b:
                print("    LoadImage -> Wan22ImageToVideoLatent.start_image;  "
                      "VAELoader -> .vae")
                print("    Выход latent Wan22ImageToVideoLatent -> KSampler.latent_image")
                print("    CLIPTextEncode(+/\u2212) -> KSampler.positive/negative НАПРЯМУЮ "
                      "(для родной схемы TI2V-5B это норма)\n")
            else:
                print("    LoadImage -> WanImageToVideo.start_image;  VAELoader -> .vae")
                print("    CLIPTextEncode(+/\u2212) -> WanImageToVideo.positive/negative")
                print("    KSampler.positive/negative/latent_image <- ВЫХОДЫ WanImageToVideo\n")
    mode = "I2V (кадр -> видео)" if (image_wf and i2v_ok) else "T2V (только текст)"
    print(f"Режим: {mode}; разрешение {args.width}x{args.height}; fps {args.fps}")
    print("Параметры видео-сэмплера (штатный шаблон 5B: steps=20, cfg=1.0, "
          "uni_pc/simple, shift=8.0, denoise=1.0):")
    report_video_sampler(base_wf)
    if (args.frame_width, args.frame_height) != (args.width, args.height):
        print(f"ВНИМАНИЕ: размер стартового кадра {args.frame_width}x{args.frame_height} "
              f"не совпадает с размером видео {args.width}x{args.height} — Wan растянет "
              "кадр в свой латент, пропорции лиц/тел исказятся. Выровняйте один из двух: "
              f"либо передайте --frame-width {args.width} --frame-height {args.height}, "
              "либо поставьте в видео-workflow тот же размер, что у кадров.")
    if not args.motion_with_appearance:
        print("Промпт движения: без описания внешности (она уже в стартовом кадре — "
              "повтор текстом заставляет Wan морфить/двоить персонажа; откат: "
              "--motion-with-appearance)")
    if args.multi_lora == "inpaint":
        if not PIL_OK:
            print("ВНИМАНИЕ: не установлен pillow — сцены с 2+ LoRA-персонажами будут "
                  "рендериться по-старому (LoRA цепочкой, лица могут сливаться). "
                  "Установите: pip install pillow")
        else:
            print("Мульти-LoRA режим: inpaint (по проходу на персонажа, без слияния лиц)")

    timing_map, timing_fps = {}, None
    if args.timing:
        timing = json.loads(Path(args.timing).read_text(encoding="utf-8"))
        timing_map = {s["scene_number"]: s["dialogue_seconds"] for s in timing["scenes"]}
        timing_fps = timing.get("fps")
        if timing_fps and timing_fps != args.fps:
            print(f"ВНИМАНИЕ: в timing.json fps={timing_fps}, а передан --fps {args.fps} — "
                  f"использую fps из timing.json ({timing_fps}), иначе рассинхрон с озвучкой")
            args.fps = int(timing_fps)
        print(f"Тайминги загружены из {args.timing} — длина сцен подгоняется под озвучку")

    # посценный план шотов из монтажного редактора (монтажный стол)
    editor_plan = {}
    if args.shot_plan:
        raw_plan = json.loads(Path(args.shot_plan).read_text(encoding="utf-8"))
        editor_plan = {int(k): v for k, v in raw_plan.items()}
        print(f"Монтажный план шотов: {args.shot_plan} "
              f"(сцен с планом: {len(editor_plan)})")

    scenes = ep["scenes"]
    if args.scenes:
        rng = args.scenes.split("-")
        a = int(rng[0])
        b = int(rng[1]) if len(rng) > 1 else a   # "5" == "5-5"
        scenes = [s for s in scenes if a <= s["scene_number"] <= b]

    print(f"Эпизод {ep['episode_number']}: \u00ab{ep['title']}\u00bb — сцен к рендеру: {len(scenes)}")
    clips = []
    for s in scenes:
        n = s["scene_number"]
        print(f"Сцена {n}/{len(scenes)}: {s['location']}")

        # план чанков сцены: из timing.json (общая формула с generate_audio.py)
        if timing_map:
            dlg = timing_map.get(n, 0.0)
            chunks = tc.plan_scene_chunks(dlg, fps=args.fps)
            total_sec = sum(chunks) / args.fps
            print(f"  реплик на {dlg:.1f} c -> {len(chunks)} чанк(ов), ~{total_sec:.1f} c видео")
            if total_sec > tc.SCENE_SOFT_MAX_SECONDS:
                print(f"  (сцена длинная — если лицо 'плывёт' в движении, "
                      f"разбейте её в сценарии на две)")
        else:
            nf = max(tc.MIN_CHUNK_FRAMES,
                     min(4 * math.ceil((args.frames - 1) / 4) + 1, tc.MAX_CHUNK_FRAMES))
            chunks = [nf]

        img_prompt = build_image_prompt(s, style, sheet) if image_wf else None
        motion_prompt = build_scene_prompt(s, style, sheet,
                                           with_appearance=args.motion_with_appearance)
        # раскадровка: сцена -> шоты с разными планами камеры (диалоговые сцены
        # по timing.json). Сумма кадров шотов = сумме чанков — синхрон с аудио тот же.
        shots = None
        dlg_s = timing_map.get(n, 0.0) if timing_map else 0.0
        plan_entry = editor_plan.get(n) if editor_plan else None
        if plan_entry and dlg_s > 0:
            # монтажный план редактора: кадры сводятся к контракту суммы
            raw_frames = [int(sh.get("frames", 0)) or 1 for sh in plan_entry.get("shots", [])]
            fixed_frames, note = tc.normalize_custom_shots(raw_frames, dlg_s, fps=args.fps)
            if fixed_frames is None:
                print(f"  ВНИМАНИЕ: план редактора для сцены {n} не сходится ({note}) — "
                      "использую автораскадровку")
            else:
                if note:
                    print(f"  план редактора сцены {n}: {note}")
                lines = scene_lines(timing, n, s, dlg_s)
                raw = assign_shots(fixed_frames, lines, args.fps)
                for sh, fr in zip(raw, fixed_frames):
                    sh["frames"] = fr
                shots = plan_framing(s, raw, lines)
                # kinds/subject из плана редактора имеют приоритет над автораскладкой
                rshots = plan_entry.get("shots", [])
                for i, sh in enumerate(shots):
                    if i < len(rshots):
                        if rshots[i].get("kind"):
                            sh["kind"] = rshots[i]["kind"]
                        if rshots[i].get("subject"):
                            sh["subject"] = rshots[i]["subject"]
                print(f"  раскадровка по плану редактора: {len(shots)} шотов")
        elif args.shots and dlg_s > 0:
            shot_frames = tc.plan_scene_shots(dlg_s, fps=args.fps)
            lines = scene_lines(timing, n, s, dlg_s)
            if len(shot_frames) > 1 and lines:
                raw = assign_shots(shot_frames, lines, args.fps)
                for sh, fr in zip(raw, shot_frames):
                    sh["frames"] = fr
                shots = plan_framing(s, raw, lines)
                print(f"  раскадровка: {len(shots)} шотов по \u2264"
                      f"{max(sh['frames'] for sh in shots) / args.fps:.1f} c "
                      f"вместо {len(chunks)} сшитых чанков (--no-shots отключает)")
        target = render_scene(s, n, chunks, motion_prompt, negative,
                              base_wf, wf_hash, image_wf, iw_hash, img_prompt,
                              sheet, style, args, clips_dir, frames_dir, shots=shots)
        clips.append(target)

    final = out_dir / f"episode_{ep['episode_number']:03d}_final.mp4"
    print("Склейка финального ролика...")
    concat(clips, final)
    print(f"\nГотово: {final}")


if __name__ == "__main__":
    main()
