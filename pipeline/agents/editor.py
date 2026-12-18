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

from ..config import ModuleContext
from ..modules.base import BaseModule, ModuleResult, ModuleStatus


class EditorAgent(BaseModule):
    id = "editor"
    title = "Монтажёр"
    kind = "agent"
    order = 60
    engine = "generate_audio.py (наложение)"
    description = ("Финальная сборка: аудиодорожка по timing.json, субтитры "
                   "(вжатые или мягкие), QC длительности и файлов выпуска.")

    def availability(self) -> tuple[bool, str]:
        import shutil
        if not shutil.which("ffmpeg"):
            return False, "в PATH нет ffmpeg (наложение звука не работает)"
        if not (self.cfg.root() / "generate_audio.py").exists():
            return False, "нет generate_audio.py в корне проекта"
        return True, ""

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
                       + (" (вжатые)" if burn else " (мягкие)"))
        args = [
            "--episode", str(ctx.episode_path),
            "--video", str(final),
            "--bible", str(ctx.bible_path),
            "--out", str(ctx.out_dir),
            "--engine", str(engine),
        ]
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
        voiced = ctx.voiced_video()
        ctx.out_dir.mkdir(parents=True, exist_ok=True)
        voiced.touch()
        (ctx.out_dir / f"episode_{ctx.episode_number:03d}.srt").touch()
        self._log("[mock] аудиодорожка собрана, субтитры вжаты, QC: 96.4 c")
        return ModuleResult(True, ModuleStatus.DONE, "[mock] выпуск собран",
                            artifacts={"voiced": str(voiced)})
