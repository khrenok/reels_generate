#!/usr/bin/env python3
"""Модуль 5: генерация видео (обёртка над generate_video.py).

Движок: generate_video.py — двухэтапный режим I2V: стартовые кадры Flux
(LoRA-персонажи) -> анимация Wan 2.2 TI2V-5B через ComfyUI API -> валидация
клипов -> склейка ffmpeg в episode_NNN_final.mp4.

Если кадровый модуль уже прогрел кэш кадров (ключи совпадают), рендер
видео стартует с готовых png — экономия ночного времени фермы.
"""

from __future__ import annotations

from ..config import ModuleContext, resolve_workflow_path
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
        # workflow видео: выбор внутри модуля (пульт) или наследование paths.workflow
        vw_name = self.cfg.module_workflow("video", "workflow",
                                           "workflows/workflow_api.json")
        vw_path = resolve_workflow_path(ctx.root, vw_name)
        if not vw_path.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"нет видео-workflow: {vw_name} (workflows/ или корень)")
        self._log(f"видео-workflow: {vw_name} "
                  + ("(выбор из пульта)" if str(self.cfg.module_args("video")
                    .get("workflow", "") or "").strip() else "(наследует paths.workflow)"))
        frame_width = int(frame_width or width)
        frame_height = int(frame_height or height)

        # кадровый workflow тот же, что выбирает модуль картинок (прогрев кэша
        # должен идти по одинаковым файлам — и image-контур, и видео-контур)
        iw_name = self.cfg.module_workflow("image", "image_workflow",
                                           "workflows/image_workflow_api.json")
        iw_path = resolve_workflow_path(ctx.root, iw_name)
        if not iw_path.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"нет кадрового workflow: {iw_name} (workflows/ или корень)")

        args = [
            "--episode", str(ctx.episode_path),
            "--workflow", str(vw_path),
            "--image-workflow", str(iw_path),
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
        # посценный план шотов из монтажного редактора (если писал его)
        shot_plan_path = ctx.out_dir / "shot_plan.json"
        if shot_plan_path.exists():
            args += ["--shot-plan", str(shot_plan_path)]
            self._log(f"подхвачен монтажный план шотов: {shot_plan_path.name}")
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
            self._mock_render(ctx, scenes)
        if not final.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                "движок отработал, но финальный mp4 не найден")
        self._log(f"финальное видео: {final.name}")
        return ModuleResult(True, ModuleStatus.DONE, "видео эпизода собрано",
                            artifacts={"final": str(final)})

    # ------------------------------------------------------------ mock

    def _mock_render(self, ctx: ModuleContext, scenes: str | None):
        """Mock-рендер ПО-НАСТОЯЩЕМУ (ffmpeg): цветные клипы сцен по timing.json.

        Редактору и пульту нужны playable-mp4 посценно, иначе монтажный стол
        нечего показывать. Длина каждого клипа = длина сцены по timing.json,
        клипы склеиваются в финал concat'ом — ровно как настоящий движок.
        """
        import json as _json
        import subprocess as _sp

        timing = ctx.timing_data() or {}
        fps = int(timing.get("fps", 24))
        ep = ctx.episode_data()
        clips_dir = ctx.out_dir / "clips"
        clips_dir.mkdir(parents=True, exist_ok=True)
        pal = ["0x1a2a3a", "0x3a1a2a", "0x1a3a2a", "0x3a2a1a", "0x2a1a3a"]

        def _sel(sc) -> list:
            sel = ep.get("scenes", [])
            if scenes:
                rng = str(scenes).split("-")
                a = int(rng[0]); b = int(rng[1]) if len(rng) > 1 else a
                sel = [s for s in sel if a <= s["scene_number"] <= b]
            return sel

        clip_paths = []
        for i, s in enumerate(_sel(scenes)):
            n = int(s["scene_number"])
            tsc = next((t for t in timing.get("scenes", [])
                        if t["scene_number"] == n), None)
            dur = float(tsc["end"] - tsc["start"]) if tsc else 2.0
            target = clips_dir / f"scene_{n:02d}.mp4"
            txt = f"S{n} · {s.get('location', '')[:20]} · {s.get('time_of_day', '')}"
            cmd = ["ffmpeg", "-y", "-f", "lavfi",
                   "-i", f"color=c={pal[i % len(pal)]}:s={704}x{1280}:r={fps}:d={dur:.2f}",
                   "-vf", (f"drawtext=text='shot {si + 1} [{kind}] "
                           "PLACEHOLDER_FOR_FIX"
                           if False else f"drawtext=text='{txt}':fontsize=26:fontcolor=white:"
                           "x=(w-text_w)/2:y=(h-text_h)/2"),
                   "-pix_fmt", "yuv420p", str(target)]
            try:
                _sp.run(cmd, check=True, capture_output=True)
                clip_paths.append(target)
                self._log(f"[mock] сцена {n}: клип {dur:.1f} c "
                          f"({target.name}) отрисован ffmpeg'ом")
            except Exception as e:
                self._log(f"[mock] сцена {n}: ffmpeg не отрисовал ({e}) — "
                          "клип-заглушка")
                target.touch()
                clip_paths.append(target)

        # шоты тоже: если есть план редактора — по клипу на шот
        plan_path = ctx.out_dir / "shot_plan.json"
        if plan_path.exists():
            plan = _json.loads(plan_path.read_text(encoding="utf-8"))
            for n_s, entry in plan.items():
                n = int(n_s)
                for si, sh in enumerate(entry.get("shots", [])):
                    frames = int(sh.get("frames", 49))
                    sprefix = f"scene_{n:02d}_s{si:02d}"
                    target = clips_dir / f"{sprefix}.mp4"
                    dur = frames / fps
                    kind = sh.get("kind", "shot")
                    cmd = ["ffmpeg", "-y", "-f", "lavfi",
                           "-i", f"color=c=0x101820:s={704}x{1280}:r={fps}:d={dur:.2f}",
                           "-vf", (f"drawtext=text='shot {si + 1} [{kind}] "
                                   f"{frames}f':fontsize=30:fontcolor=white:"
                                   "x=(w-text_w)/2:y=(h-text_h)/2"),
                           "-pix_fmt", "yuv420p", str(target)]
                    try:
                        _sp.run(cmd, check=True, capture_output=True)
                        self._log(f"[mock] шот {n}-{si + 1} [{kind}]: "
                                  f"клип {dur:.1f} c")
                    except Exception:
                        target.touch()

        if not clip_paths:
            return
        # финал: склейка клипов сцен
        lst = ctx.out_dir / "_concat.txt"
        lst.write_text("".join(f"file '{p.resolve().as_posix()}'\n"
                               for p in clip_paths), encoding="utf-8")
        try:
            _sp.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                     "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
                     str(ctx.final_video())], check=True, capture_output=True)
            self._log(f"[mock] финальный ролик собран из клипов сцен: "
                      f"{ctx.final_video().name}")
        except Exception as e:
            self._log(f"[mock] склейка не удалась ({e}) — файл-заглушка")
            ctx.final_video().touch()
        finally:
            lst.unlink(missing_ok=True)
