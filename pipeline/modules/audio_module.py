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
        """Мок-режим: правдоподобный timing.json, чтобы цепь поехала дальше.

        lines заполняются репликами сцены (пропорционально длине текста):
        иначе пустые субтитры и раскадровка шотов молчат даже в демо."""
        import timing_core as tc

        ctx.timing_path.parent.mkdir(parents=True, exist_ok=True)
        ep = ctx.episode_data() if ctx.episode_path.exists() else {"scenes": []}
        t, total_lines = 0.0, 0.0
        scenes_out, lines_out = [], []
        for i, s in enumerate(ep.get("scenes", [])):
            n = s.get("scene_number", i + 1)
            dlg = s.get("dialogue", []) or []
            weights = [max(len(str(d.get("line", ""))), 1) for d in dlg] or [1]
            speech = 14.2 if dlg else 0.0
            video = tc.scene_video_seconds(speech, fps=24)
            start = t
            cur = tc.SCENE_START_PAD
            for d, w in zip(dlg, weights):
                dur = speech * w / sum(weights)
                lines_out.append({"scene_number": n,
                                  "character": d.get("character", "?"),
                                  "line": d.get("line", ""),
                                  "start": round(cur, 2),
                                  "seconds": round(dur, 2)})
                cur += dur + tc.PAUSE_BETWEEN_LINES
            scenes_out.append({
                "scene_number": n,
                "dialogue_seconds": round(speech, 2),
                "start": round(start, 2),
                "end": round(start + video, 2),
            })
            t += video
        timing = {
            "episode": ctx.episode_number,
            "fps": 24,
            "total_seconds": round(t, 2),
            "lines": lines_out,
            "scenes": scenes_out,
        }
        ctx.timing_path.write_text(json.dumps(timing, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
