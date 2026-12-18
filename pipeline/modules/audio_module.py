#!/usr/bin/env python3
"""Модуль 3: генерация звука (обёртка над generate_audio.py, режим замера).

Движок: generate_audio.py --timing-only — озвучивает реплики голосами
персонажей (Silero/Chatterbox по bible), пишет timing.json (длительности
сцен — общий контракт с контуром видео через timing_core.py) и wav-кэш.

Замер идёт ДО видео: режиссёр по timing.json решает, укладывается ли серия
в лимит 2-3 минут. Финальное наложение звука на видео — работа Монтажёра.
"""

from __future__ import annotations

import json

from ..config import ModuleContext
from .base import BaseModule, ModuleResult, ModuleStatus


class AudioModule(BaseModule):
    id = "audio"
    title = "Звук"
    kind = "module"
    order = 30
    engine = "generate_audio.py"
    description = ("Озвучка реплик голосами персонажей (Silero/Chatterbox по "
                   "bible) и замер таймингов сцен -> timing.json для видео-контура.")

    def availability(self) -> tuple[bool, str]:
        # движок сам разруливает движки (silero лениво, chatterbox опционально),
        # от пульта нужен только сам скрипт и ffmpeg
        if not (self.cfg.root() / self.engine).exists():
            return False, f"нет {self.engine} в корне проекта"
        import shutil
        if not shutil.which("ffmpeg"):
            return False, "в PATH нет ffmpeg (наложение и замер не работают)"
        return True, ""

    def run(self, ctx: ModuleContext, engine: str | None = None,
            force: bool = False) -> ModuleResult:
        engine = engine or self.cfg.pipeline.get("engine", "auto")
        args = [
            "--episode", str(ctx.episode_path),
            "--bible", str(ctx.bible_path),
            "--out", str(ctx.out_dir),
            "--timing-only",
            "--engine", str(engine),
        ]
        if force:
            args.append("--force")

        code = self._run_py(ctx, self.engine, args, mock_lines=[
            "[mock] озвучиваю реплики (silero/kseniya)...",
            "[mock] тайминги сцен посчитаны",
        ])
        if code != 0:
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"generate_audio.py завершился с кодом {code}")

        if self.is_mock():
            self._write_mock_timing(ctx)
        timing = ctx.timing_data()
        if timing is None:
            return ModuleResult(False, ModuleStatus.ERROR,
                                "движок отработал, но timing.json не найден")
        total = float(timing.get("total_seconds", 0.0))
        limit = float(self.cfg.pipeline.get("max_episode_seconds", 190))
        verdict = "укладывается в лимит" if total <= limit else "ПРЕВЫШЕН лимит"
        self._log(f"озвучка ~{total:.1f} c (лимит {limit:.0f} c): {verdict}")
        return ModuleResult(True, ModuleStatus.DONE,
                            f"тайминги готовы: ~{total:.1f} c — {verdict}",
                            artifacts={"timing": str(ctx.timing_path),
                                       "audio_dir": str(ctx.out_dir / "audio")})

    def _write_mock_timing(self, ctx: ModuleContext):
        """Мок-режим: правдоподобный timing.json, чтобы цепь поехала дальше."""
        ctx.timing_path.parent.mkdir(parents=True, exist_ok=True)
        scenes = ctx.episode_data().get("scenes", []) if ctx.episode_path.exists() else []
        timing = {
            "episode": ctx.episode_number,
            "fps": 24,
            "total_seconds": 96.4,
            "lines": [],
            "scenes": [
                {
                    "scene_number": s.get("scene_number", i + 1),
                    "dialogue_seconds": 14.2,
                    "start": round(i * 19.3, 2),
                    "end": round((i + 1) * 19.3, 2),
                }
                for i, s in enumerate(scenes)
            ],
        }
        ctx.timing_path.write_text(json.dumps(timing, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
