#!/usr/bin/env python3
"""Агент-Монтажёр: финальная сборка и контроль качества выпуска.

Раньше «наложи звук и субтитры» было хвостом generate_audio.py, который
ферма звала второй раз за вечер. Теперь это отдельная роль с QC:

  * собирает voiced-ролик: голосовая дорожка по timing.json + .srt;
  * вжигает субтитры (по умолчанию — рилсы дорожку mov_text не показывают);
  * QC: длительность финала против озвучки, наличие voiced-файла;
  * события с префиксом «МОНТАЖЁР:» — видно в консоли пульта.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from ..config import ModuleContext
from ..modules.base import BaseModule, ModuleResult, ModuleStatus


class EditorAgent(BaseModule):
    id = "editor"
    title = "Монтажёр"
    kind = "agent"
    order = 60
    engine = "generate_audio.py (наложение)"
    description = ("Финальная сборка: аудиодорожка по timing.json, субтитры "
                   "(вжатые или мягкие), фоновая музыка, QC длительности "
                   "и файлов выпуска.")

    def availability(self) -> tuple[bool, str]:
        import shutil
        if not shutil.which("ffmpeg"):
            return False, "в PATH нет ffmpeg (наложение звука не работает)"
        if not (self.cfg.root() / "generate_audio.py").exists():
            return False, "нет generate_audio.py в корне проекта"
        return True, ""

    # ------------------------------------------------- настройки выпуска

    def _sub_size(self) -> int:
        """Глобальный размер вжатых титров (перекрывается флажком сцены)."""
        try:
            return int(self.cfg.pipeline.get("subtitles_size", 18) or 18)
        except (TypeError, ValueError):
            return 18

    def _music(self) -> tuple[str, float]:
        """(путь к файлу музыки или '', громкость) из settings.json."""
        m = self.cfg.music_settings()
        if not m["enabled"] or not m["file"]:
            return "", 0.0
        p = self.cfg.root() / m["file"]
        return (str(p), float(m["volume"])) if p.is_file() else ("", 0.0)

    def run(self, ctx: ModuleContext, engine: str | None = None,
            burn: bool | None = None, force: bool = False) -> ModuleResult:
        engine = engine or self.cfg.pipeline.get("engine", "auto")
        if burn is None:
            burn = bool(self.cfg.pipeline.get("burn_subtitles", True))

        final = ctx.final_video()
        if not final.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"нет финального видео ({final.name}) — "
                                "сначала прогоните видео-контур")

        if self.is_mock():
            return self._mock(ctx)

        self._decision(f"montage: склеиваю {final.name} + звук + субтитры"
                       + (f" (вжатые, {self._sub_size()} px)" if burn else " (мягкие)"))
        args = [
            "--episode", str(ctx.episode_path),
            "--video", str(final),
            "--bible", str(ctx.bible_path),
            "--out", str(ctx.out_dir),
            "--engine", str(engine),
            "--sub-size", str(self._sub_size()),
        ]
        music, vol = self._music()
        if music:
            args += ["--music", music, "--music-volume", f"{vol:.2f}"]
            self._decision(f"montage: фоновая музыка {music} (громкость {vol:.2f})")
        if burn:
            args.append("--burn")
        if force:
            args.append("--force")

        code = self._run_py(ctx, "generate_audio.py", args, mock_lines=[])
        if code != 0:
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"наложение звука завершилось с кодом {code}")

        voiced = ctx.voiced_video()
        if not voiced.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                "движок отработал, но voiced-ролика нет")
        qc = self._qc(ctx, voiced, final)
        return ModuleResult(True, ModuleStatus.DONE,
                            f"выпуск готов: {voiced.name}; {qc}",
                            artifacts={"voiced": str(voiced),
                                       "srt": str(ctx.out_dir /
                                                  f"episode_{ctx.episode_number:03d}.srt")})

    # ---------------------------------------------------------------- QC

    def _qc(self, ctx: ModuleContext, voiced, final) -> str:
        """Контроль качества: длительности выпуска против озвучки/видео."""
        try:
            voiced_sec = self._probe_duration(voiced)
            final_sec = self._probe_duration(final)
        except Exception as e:
            return f"ffprobe недоступен ({e}) — QC пропущен"
        timing = ctx.timing_data() or {}
        voice_sec = float(timing.get("total_seconds", 0.0))
        notes = [f"voiced {voiced_sec:.1f} c, видео {final_sec:.1f} c"]
        if voice_sec and abs(voiced_sec - voice_sec) > 3.0:
            notes.append(f"озвучка была {voice_sec:.1f} c — расхождение "
                         f"{abs(voiced_sec - voice_sec):.1f} c, проверьте стыки")
        return "; ".join(notes)

    @staticmethod
    def _probe_duration(path) -> float:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=30)
        return float(probe.stdout.strip())

    def _mock(self, ctx: ModuleContext) -> ModuleResult:
        """Мок-сборка выпуска — но файлы настоящие: редактору нужен playable mp4.

        voiced = копия финала (кропнутая до длительности озвучки по timing.json),
        srt = субтитры из timing.json (сцены с выключенными титрами — без строк),
        фоновая музыка (если задана в settings.json) — подмешивается ffmpeg'ом.
        Так монтажный стол и пульт показывают настоящий играбельный ролик
        даже в демо-режиме без TTS/ComfyUI.
        """
        voiced = ctx.voiced_video()
        ctx.out_dir.mkdir(parents=True, exist_ok=True)
        import shutil as _sh
        final = ctx.final_video()
        if final.exists() and final.stat().st_size > 0:
            _sh.copyfile(final, voiced)
        else:
            voiced.touch()
        # титры по-сценам: выкидываем реплики сцен, где титры выключены флажком
        try:
            ep = ctx.episode_data()
            subs_off = {int(s["scene_number"]) for s in ep.get("scenes", [])
                        if not s.get("subtitles", True)}
        except Exception:
            subs_off = set()
        # srt из timing.json (если есть) — по строкам реплик
        timing = ctx.timing_data() or {}
        entries = []
        cursor = {}
        for s in timing.get("scenes", []):
            cursor[s["scene_number"]] = float(s.get("start", 0.0))
        for ln in timing.get("lines", []):
            n = ln.get("scene_number")
            st = cursor.get(n, 0.0) + float(ln.get("start", 0.0))
            dur = float(ln.get("seconds", 2.0))
            if n in subs_off:
                continue
            entries.append((st, st + dur, f"{ln.get('character', '')}: "
                                         f"{ln.get('line', '')}"))
        srt_path = ctx.out_dir / f"episode_{ctx.episode_number:03d}.srt"

        def _srt_time(sec: float) -> str:
            h = int(sec // 3600); sec -= h * 3600
            m = int(sec // 60);   sec -= m * 60
            s = int(sec);         ms = int((sec - s) * 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

        with open(srt_path, "w", encoding="utf-8") as f:
            for i, (a, b, text) in enumerate(entries, 1):
                f.write(f"{i}\n{_srt_time(a)} --> {_srt_time(b)}\n{text}\n\n")
        music_note = ""
        music, vol = self._music()
        if music and voiced.exists() and voiced.stat().st_size > 0:
            try:
                self._mix_music(voiced, music, vol)
                music_note = f", музыка подмешана ({Path(music).name})"
            except Exception as e:
                music_note = f", музыка не подмешалась ({e})"
        self._log(f"[mock] voiced-ролик собран ({voiced.name}), "
                  f"субтитры: {srt_path.name} ({len(entries)} реплик)"
                  + music_note)
        return ModuleResult(True, ModuleStatus.DONE, "[mock] выпуск собран",
                            artifacts={"voiced": str(voiced),
                                       "srt": str(srt_path)})

    def _mix_music(self, voiced, music: str, vol: float) -> None:
        """Подмешать зацикленную музыку в готовый voiced (ffmpeg, in-place).

        Ролик без аудиодорожки (мок-клипы) не ломает микш: музыка мешается
        на пустой дорожке нужной длины.
        """
        import subprocess as _sp
        dur = self._probe_duration(voiced)
        probe = _sp.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=codec_type", "-of", "csv=p=0", str(voiced)],
            capture_output=True, text=True, timeout=30)
        has_audio = bool(probe.stdout.strip())
        tmp = str(voiced) + ".music.mp4"
        vol = max(0.02, min(1.0, vol))
        if has_audio:
            graph = (f"[1:a]volume={vol:.2f}[m];"
                     f"[0:a]apad=whole_dur={dur:.3f}[v];[v][m]amix=inputs=2:"
                     "duration=first:normalize=0[a]")
            maps = ["-map", "0:v", "-map", "[a]"]
        else:
            graph = f"[1:a]volume={vol:.2f},apad=whole_dur={dur:.3f}[a]"
            maps = ["-map", "0:v", "-map", "[a]"]
        _sp.run(
            ["ffmpeg", "-y", "-i", str(voiced), "-stream_loop", "-1",
             "-i", str(Path(music)),
             "-filter_complex", graph, *maps,
             "-c:v", "copy", "-c:a", "aac", "-t", f"{dur:.3f}", str(tmp)],
            check=True, capture_output=True)
        Path(tmp).replace(voiced)
