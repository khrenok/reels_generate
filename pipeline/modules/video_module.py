#!/usr/bin/env python3
"""Модуль 5: генерация видео (обёртка над generate_video.py).

Движок: generate_video.py — двухэтапный режим I2V: стартовые кадры Flux
(LoRA-персонажи) -> анимация Wan 2.2 TI2V-5B через ComfyUI API -> валидация
клипов -> склейка ffmpeg в episode_NNN_final.mp4.

Если кадровый модуль уже прогрел кэш кадров (ключи совпадают), рендер
видео стартует с готовых png — экономия ночного времени фермы.
"""

from __future__ import annotations

from ..config import ModuleContext
from .base import BaseModule, ModuleResult, ModuleStatus, find_spec_ok


class VideoModule(BaseModule):
    id = "video"
    title = "Видео"
    kind = "module"
    order = 50
    engine = "generate_video.py"
    description = ("Анимация сцен (Wan 2.2 TI2V-5B I2V через ComfyUI) со "
                   "стартовых кадров Flux: шоты с разными планами, валидация "
                   "клипов, склейка в episode_NNN_final.mp4.")

    def availability(self) -> tuple[bool, str]:
        if not find_spec_ok("requests"):
            return False, "нет пакета requests: pip install requests"
        if not (self.cfg.root() / self.engine).exists():
            return False, f"нет {self.engine} в корне проекта"
        return True, ""

    def run(self, ctx: ModuleContext, width: int = 704, height: int = 1280,
            frame_width: int | None = None, frame_height: int | None = None,
            steps: int = 0, shots: bool = True, lora_strength: float = 0.9,
            multi_lora: str = "inpaint", force: bool = False,
            max_wait: int = 1800, scenes: str | None = None) -> ModuleResult:
        if not ctx.episode_path.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"нет файла эпизода: {ctx.episode_path.name}")
        if not ctx.workflow_path.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"нет видео-workflow: {ctx.workflow_path.name}")
        frame_width = int(frame_width or width)
        frame_height = int(frame_height or height)

        args = [
            "--episode", str(ctx.episode_path),
            "--workflow", str(ctx.workflow_path),
            "--image-workflow", str(ctx.image_workflow_path),
            "--bible", str(ctx.bible_path),
            "--out", str(ctx.out_dir),
            "--width", str(int(width)), "--height", str(int(height)),
            "--frame-width", str(frame_width), "--frame-height", str(frame_height),
            "--lora-strength", str(float(lora_strength)),
            "--multi-lora", str(multi_lora),
            "--max-wait", str(int(max_wait)),
        ]
        if ctx.timing_path.exists():
            args += ["--timing", str(ctx.timing_path)]
        else:
            self._log("timing.json не найден — длина сцен из --frames по умолчанию "
                      "(запустите модуль звука сначала)")
        if steps:
            args += ["--steps", str(int(steps))]
        if not shots:
            args.append("--no-shots")
        if force:
            args.append("--force")
        if scenes:
            args += ["--scenes", str(scenes)]

        code = self._run_py(ctx, self.engine, args, mock_lines=[
            "[mock] сцена 1: кадр из кэша, I2V 121 кадр (~5 c)",
            "[mock] сцена 2: кадр из кэша, I2V 121 кадр (~5 c)",
            "[mock] склейка финального ролика ffmpeg'ом",
        ])
        if code != 0:
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"generate_video.py завершился с кодом {code}")

        final = ctx.final_video()
        if self.is_mock():
            ctx.out_dir.mkdir(parents=True, exist_ok=True)
            final.touch()
        if not final.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                "движок отработал, но финальный mp4 не найден")
        self._log(f"финальное видео: {final.name}")
        return ModuleResult(True, ModuleStatus.DONE, "видео эпизода собрано",
                            artifacts={"final": str(final)})
