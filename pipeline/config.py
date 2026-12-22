#!/usr/bin/env python3
"""Конфигурация пайплайна (settings.json) и контекст запуска модуля.

settings.json — живой файл рядом со скриптами: веб-пульт пишет в него,
клики «включить/выключить модуль» и правки настроек переживают перезапуск.
Существующие движки (generate_*.py) не трогаем — они остаются источником
правды по умолчанию, а settings.json задаёт ВКЛ/ВЫКЛ модулей и аргументы.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

# дефолт, если в settings.json нет ни models.*, ни paths.model
DEFAULT_LLM_MODEL = "t-tech/T-pro-it-2.1:q4_K_M"

DEFAULT_SETTINGS: dict[str, Any] = {
    "pipeline": {
        # жёсткий потолок серии, сек (синхронен timing_core.EPISODE_MAX_SECONDS / start.ps1)
        "max_episode_seconds": 190,
        # вжигать субтитры в картинку (рилсы без звуковой дорожки не показывают mov_text)
        "burn_subtitles": True,
        # размер шрифта вжатых титров, px (per-scene override — в сцене эпизода)
        "subtitles_size": 18,
        # движок озвучки: auto | silero | chatterbox (см. VOICES_GUIDE.md)
        "engine": "auto",
        # не пропускать серии длиннее лимита (аналог -AllowLongEpisodes в start.ps1)
        "allow_long": False,
        # демо-режим: модули имитируют работу и рисуют артефакты-заглушки
        # (посмотреть пульт без Ollama/ComfyUI/TTS — и для smoke-теста)
        "mock": False,
    },
    "paths": {
        "comfy_url": "http://127.0.0.1:8188",
        "ollama_url": "http://127.0.0.1:11434",
        # модель по умолчанию для ВСЕХ LLM-контуров; перекрывается models.*.
        # здесь же живёт выбор модели видео-модели (generate_video.py берёт её
        # из workflow-файла, поэтому model в paths — только про LLM)
        "model": "t-tech/T-pro-it-2.1:q4_K_M",
        "workflow": "workflows/workflow_api.json",
        "image_workflow": "workflows/image_workflow_api.json",
    },
    # выбор модели для LLM-контуров из пульта, чтобы не лазить в скрипты:
    #   script  — контур 1 (generate_episode.py): сценарий эпизода
    #   dialogue — контур реплик (polish/shorten)
    # пустая строка/None = наследовать paths.model
    "models": {
        "script": "",
        "dialogue": "",
    },
    # фоновая музыка на общей аудиодорожке выпуска (мешается в Монтажёром):
    # file — путь от корня проекта (mp3/wav/ogg/m4a), громкость 0..1
    "music": {
        "enabled": False,
        "file": "",
        "volume": 0.25,
    },
    "modules": {
        "script":   {"enabled": True,  "args": {"episodes": 1}},
        "dialogue": {"enabled": False, "args": {"mode": "polish"}},
        "audio":    {"enabled": True,  "args": {}},
        "image":    {"enabled": True,  "args": {
            # workflow кадров: '' = наследует paths.image_workflow; выбор —
            # прямо в карточке модуля пульта (/api/workflows)
            "workflow": "",
            "frame_width": 704, "frame_height": 1280,
            "lora_strength": 0.9, "multi_lora": "inpaint", "inpaint_denoise": 1.0,
        }},
        "video":    {"enabled": True,  "args": {
            # workflow видео (I2V): '' = наследует paths.workflow; выбор —
            # прямо в карточке модуля пульта (/api/workflows)
            "workflow": "",
            "width": 704, "height": 1280, "steps": 0, "shots": True, "max_wait": 1800,
        }},
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def resolve_workflow_path(root: Path, name: str) -> Path:
    """Путь к workflow-файлу: канонически файлы лежат в workflows/, но
    поддерживаем и легаси-раскладку в корне (старые фермы, сгенерированные
    settings.json, выборы из пульта). Порядок поиска:
      как задано -> корень/<имя файла> -> workflows/<имя файла>.
    Ничего не нашлось — возвращаем как задано (ошибка покажет честный путь)."""
    root = Path(root)
    p = Path(str(name or "").strip())
    if not str(p) or str(p) == ".":
        return root / "workflows"
    if p.is_absolute():
        return p
    if (root / p).exists():
        return root / p
    if (root / p.name).exists():
        return root / p.name
    if (root / "workflows" / p.name).exists():
        return root / "workflows" / p.name
    return root / p


class PipelineConfig:
    """Читает/пишет settings.json; отсутствующие ключи добирает из дефолтов."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else ROOT / "settings.json"
        loaded: dict = {}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"(settings.json не читается ({e}) — использую дефолты)")
        self.data = _deep_merge(DEFAULT_SETTINGS, loaded)

    # --- общий доступ ---

    def root(self) -> Path:
        """Корень проекта = папка settings.json (движки лежат рядом)."""
        return self.path.parent

    @property
    def pipeline(self) -> dict:
        return self.data["pipeline"]

    @property
    def paths(self) -> dict:
        return self.data["paths"]

    @property
    def mock(self) -> bool:
        return bool(self.pipeline.get("mock", False))

    # --- модели LLM (контур сценария и контур реплик) ---

    def llm_model(self, contour: str) -> str:
        """Модель для контура ('script' | 'dialogue').

        Приоритет: models.<contour> (выбор из пульта) -> paths.model.
        Пустая строка в models.<contour> = «наследует paths.model».
        """
        if contour not in DEFAULT_SETTINGS["models"]:
            raise ValueError(f"неизвестный LLM-контур: {contour} (script|dialogue)")
        chosen = str(self.data.get("models", {}).get(contour, "") or "").strip()
        if chosen:
            return chosen
        return str(self.paths.get("model", DEFAULT_LLM_MODEL) or
                   DEFAULT_LLM_MODEL).strip()

    def set_llm_model(self, contour: str, model: str) -> None:
        """Записать выбор модели контура в settings.json ('' = наследовать)."""
        if contour not in DEFAULT_SETTINGS["models"]:
            raise ValueError(f"неизвестный LLM-контур: {contour} (script|dialogue)")
        models = self.data.setdefault("models", {})
        models[contour] = str(model or "").strip()
        self.save()

    def llm_overridden(self, contour: str) -> bool:
        """Выбран ли для контура своя модель (не наследование paths.model)."""
        return bool(str(self.data.get("models", {}).get(contour, "") or "").strip())

    # --- музыка выпуска ---

    def music_settings(self) -> dict:
        """Фоновая музыка: {enabled, file, volume} из settings.json."""
        m = dict(self.data.get("music", {}))
        m.setdefault("enabled", False)
        m.setdefault("file", "")
        m.setdefault("volume", 0.25)
        m["enabled"] = bool(m["enabled"])
        m["file"] = str(m["file"] or "").strip()
        try:
            m["volume"] = min(1.0, max(0.02, float(m["volume"])))
        except (TypeError, ValueError):
            m["volume"] = 0.25
        return m

    def music_path(self) -> Path | None:
        """Путь к файлу музыки (относительно корня) или None, если не задан/нет файла."""
        m = self.music_settings()
        if not m["enabled"] or not m["file"]:
            return None
        p = self.root() / m["file"]
        return p if p.is_file() else None

    def set_music(self, enabled: bool, file: str, volume: float) -> None:
        self.data["music"] = {
            "enabled": bool(enabled),
            "file": str(file or "").strip(),
            "volume": min(1.0, max(0.02, float(volume or 0.25))),
        }
        self.save()

    def save(self):
        self.path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # --- модули ---

    def module_block(self, module_id: str) -> dict:
        return self.data["modules"].get(module_id, {"enabled": True, "args": {}})

    def module_enabled(self, module_id: str) -> bool:
        return bool(self.module_block(module_id).get("enabled", True))

    def module_args(self, module_id: str) -> dict:
        return dict(self.module_block(module_id).get("args", {}))

    def module_workflow(self, module_id: str, paths_key: str,
                        default_file: str) -> str:
        """Имя workflow-файла модуля ('video' | 'image').

        Приоритет: выбор из пульта (modules.<id>.args.workflow) ->
        наследование paths.<paths_key>. Пусто и там и там — дефолт фермы
        (workflows/<name>, корень — легаси).
        """
        chosen = str(self.module_args(module_id).get("workflow", "") or "").strip()
        if chosen:
            return chosen
        inherited = str(self.paths.get(paths_key, "") or "").strip()
        return inherited or default_file

    def set_module(self, module_id: str, enabled: bool | None = None,
                   args: dict | None = None):
        blocks = self.data.setdefault("modules", {})
        block = blocks.setdefault(module_id, {"enabled": True, "args": {}})
        if enabled is not None:
            block["enabled"] = bool(enabled)
        if args is not None:
            merged = dict(block.get("args", {}))
            merged.update(args)
            block["args"] = merged
        self.save()

    def replace_settings(self, new_data: dict) -> list[str]:
        """Полная замена настроек (из JSON-редактора пульта). Валидирует форму."""
        if not isinstance(new_data, dict):
            raise ValueError("настройки должны быть JSON-объектом")
        for key in ("pipeline", "paths", "modules"):
            if key not in new_data or not isinstance(new_data[key], dict):
                raise ValueError(f"в настройках нет раздела '{key}' или он не объект")
        known = set(DEFAULT_SETTINGS["modules"])
        unknown = set(new_data["modules"]) - known
        if unknown:
            raise ValueError(f"неизвестные модули в настройках: {', '.join(sorted(unknown))}")
        # прогоняем через merge — пользователь не обязан держать все ключи
        self.data = _deep_merge(DEFAULT_SETTINGS, new_data)
        self.save()
        return unknown


@dataclass
class ModuleContext:
    """Всё, что нужно модулю для одного прогона эпизода.

    Пути вычисляются один раз раннером, модули их не изобретают —
    та же дисциплина, что в start.ps1 ($AI/$VIDEO/output/epNNN).
    """

    root: Path
    episode_number: int
    bible_path: Path
    episode_path: Path
    out_dir: Path
    timing_path: Path
    artifacts: dict = field(default_factory=dict)

    @classmethod
    def for_episode(cls, root: Path, number: int) -> "ModuleContext":
        root = Path(root)
        return cls(
            root=root,
            episode_number=int(number),
            bible_path=root / "story_bible.json",
            episode_path=root / "episodes" / f"ep{number:03d}.json",
            out_dir=root / "output" / f"ep{number:03d}",
            timing_path=root / "output" / f"ep{number:03d}" / "timing.json",
        )

    # --- помощники над данными эпизода ---

    def episode_data(self) -> dict:
        return json.loads(self.episode_path.read_text(encoding="utf-8"))

    def save_episode_data(self, ep: dict):
        self.episode_path.parent.mkdir(parents=True, exist_ok=True)
        self.episode_path.write_text(
            json.dumps(ep, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def timing_data(self) -> dict | None:
        if not self.timing_path.exists():
            return None
        try:
            return json.loads(self.timing_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def final_video(self) -> Path:
        return self.out_dir / f"episode_{self.episode_number:03d}_final.mp4"

    def voiced_video(self) -> Path:
        return self.out_dir / f"episode_{self.episode_number:03d}_voiced.mp4"


def next_episode_number(bible_path: Path) -> int:
    """Номер следующего эпизода по рабочей памяти сериала (current_state)."""
    try:
        bible = json.loads(Path(bible_path).read_text(encoding="utf-8"))
        return int(bible.get("current_state", {}).get("last_episode", 0)) + 1
    except Exception:
        # bible нет/битая — считаем по существующим файлам episodes/epNNN.json
        eps_dir = Path(bible_path).parent / "episodes"
        nums = sorted(
            int(p.stem[2:]) for p in eps_dir.glob("ep*.json") if p.stem[2:].isdigit()
        )
        return (nums[-1] + 1) if nums else 1


def list_episodes(root: Path) -> list[dict]:
    """Эпизоды в episodes/ + что уже готово по артефактам output/epNNN."""
    root = Path(root)
    eps_dir = root / "episodes"
    out: list[dict] = []
    if eps_dir.exists():
        for p in sorted(eps_dir.glob("ep*.json")):
            num_s = p.stem[2:]
            if not num_s.isdigit():
                continue
            n = int(num_s)
            ctx = ModuleContext.for_episode(root, n)
            timing = ctx.timing_data()
            out.append({
                "number": n,
                "title": _safe_title(p),
                "has_timing": timing is not None,
                "total_seconds": (timing or {}).get("total_seconds"),
                "has_final": ctx.final_video().exists(),
                "has_voiced": ctx.voiced_video().exists(),
                "modified": p.stat().st_mtime,
            })
    return out


def _safe_title(p: Path) -> str:
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("title", "")
    except Exception:
        return ""
