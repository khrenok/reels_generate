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
        try:
            made = self._build_scene_audios(ctx)
            if made:
                self._log(f"посценное аудио для плеера редактора: {made} wav "
                          f"(output/…/audio/scene_NN.wav)")
        except Exception as e:
            self._log(f"посценное аудио не собрано ({e}) — плеер сцены будет без звука")
        total = float(timing.get("total_seconds", 0.0))
        limit = float(self.cfg.pipeline.get("max_episode_seconds", 190))
        verdict = "укладывается в лимит" if total <= limit else "ПРЕВЫШЕН лимит"
        self._log(f"озвучка ~{total:.1f} c (лимит {limit:.0f} c): {verdict}")
        return ModuleResult(True, ModuleStatus.DONE,
                            f"тайминги готовы: ~{total:.1f} c — {verdict}",
                            artifacts={"timing": str(ctx.timing_path),
                                       "audio_dir": str(ctx.out_dir / "audio")})

    # ------------------------------------------------- посценные аудио

    @staticmethod
    def _wav_dur(p) -> float | None:
        """Длина wav (движок пишет честный PCM wav — читаем напрямую)."""
        import wave
        try:
            with wave.open(str(p), "rb") as w:
                return w.getnframes() / float(w.getframerate() or 48000)
        except Exception:
            return None

    def _build_scene_audios(self, ctx: ModuleContext) -> int:
        """Аудио ДИАЛОГОВ СЦЕНЫ отдельно — для проигрывания в редакторе.

        В бою: реальные wav реплик сцены, поставленные на свои позиции по
        timing.json (тот же приём, что у движка при сборке общей дорожки).
        В моке/без кэша: тон-заглушка длины сцены — плеер живой и в демо.
        Имя кэша wav движка: line_{i:03d}_{hash}.wav, i — номер реплики
        ПО ЭПИЗОДУ (порядок сцен -> реплик), — совпадает с порядком lines
        в timing.json, поэтому ищем пары «индекс + длительность».
        """
        import subprocess as _sp

        timing = ctx.timing_data() or {}
        tmap = {int(s["scene_number"]): s for s in timing.get("scenes", [])}
        lmap: dict[int, list] = {}
        for ln in timing.get("lines", []):
            lmap.setdefault(int(ln.get("scene_number", 0)), []).append(ln)
        ep = ctx.episode_data()
        audio_dir = ctx.out_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)

        made = 0
        idx = 0                      # глобальный номер реплики по эпизоду
        for s in ep.get("scenes", []):
            n = int(s.get("scene_number", 0))
            dlg = s.get("dialogue", []) or []
            tsc = tmap.get(n)
            if tsc is None:
                idx += len(dlg)
                continue
            tlines = lmap.get(n, [])
            wavs = []                  # [(wav_path, start_внутри_сцены)]
            for j in range(min(len(dlg), len(tlines))):
                idx += 1
                want = float(tlines[j].get("seconds", 0.0) or 0.0)
                best, best_d = None, 1e9
                for p in audio_dir.glob(f"line_{idx:03d}_*.wav"):
                    dur = self._wav_dur(p)
                    if dur is None:
                        continue
                    if abs(dur - want) < best_d:
                        best, best_d = p, abs(dur - want)
                if best is not None and best_d <= 0.35:
                    wavs.append((best, float(tlines[j].get("start", 0.0) or 0.0)))
            idx += max(0, len(dlg) - min(len(dlg), len(tlines)))
            target = audio_dir / f"scene_{n:02d}.wav"
            dur = max(0.5, float(tsc.get("end", 0.0) or 0.0) -
                      float(tsc.get("start", 0.0) or 0.0))
            if wavs:
                inputs, filters, mix = [], [], []
                for i, (p, start) in enumerate(wavs):
                    inputs += ["-i", str(p)]
                    ms = int(max(0.0, start) * 1000)
                    filters.append(f"[{i}:a]adelay={ms}|{ms}[a{i}]")
                    mix.append(f"[a{i}]")
                fg = (";".join(filters) + f";{''.join(mix)}"
                        f"amix=inputs={len(wavs)}:normalize=0:duration=longest[aout]")
                cmd = ["ffmpeg", "-y", *inputs, "-filter_complex", fg,
                       "-map", "[aout]", "-t", f"{dur:.2f}", "-ar", "48000",
                       str(target)]
                try:
                    _sp.run(cmd, check=True, capture_output=True)
                    made += 1
                except Exception:
                    pass
            else:
                # мок или кэш не подобрался: тихий периодический тон той же длины
                cmd = ["ffmpeg", "-y", "-f", "lavfi",
                       "-i", "sine=frequency=330:beep_factor=4:sample_rate=48000",
                       "-af", "volume=0.12", "-t", f"{dur:.2f}", str(target)]
                try:
                    _sp.run(cmd, check=True, capture_output=True)
                    made += 1
                except Exception:
                    pass
        return made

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
