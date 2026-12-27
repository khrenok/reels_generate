#!/usr/bin/env python3
"""Модуль 4: генерация картинок на базе LORA (стартовые кадры сцен).

Это НЕ новая реализация — модуль импортирует проверенные фермой функции
generate_video.py (generate_start_frame, планирование шотов, промпты,
мульти-LoRA inpaint) и прогоняет ТОЛЬКО кадровую часть. Прогонялка
стартовых кадров отдельно от I2V даёт:

  * тест внешности LoRA-персонажей без ночного рендера видео;
  * прогрев кэша кадров: видео-контур позже возьмёт их из кэша (ключи
    совпадают, т.к. вызовы те же);
  * быструю итерацию по промптам bible (внешность/стиль) по одной сцене.

Нужен ComfyUI (Flux image-workflow), timing.json — опционален: без него
кадры рендерятся по одному на сцену (как в --no-shots режиме видео).
"""

from __future__ import annotations

import json

from ..config import ModuleContext, resolve_workflow_path
from .base import BaseModule, ModuleResult, ModuleStatus, find_spec_ok


class ImageModule(BaseModule):
    id = "image"
    title = "Картинки (LoRA)"
    kind = "module"
    order = 40
    engine = "generate_video.py (кадровая часть)"
    description = ("Стартовые кадры сцен (Flux + LoRA-персонажи, мульти-LoRA "
                   "inpaint по layout) — без рендера видео. Тест внешности и "
                   "прогрев кэша кадров для видео-контура.")

    def availability(self) -> tuple[bool, str]:
        if not find_spec_ok("requests"):
            return False, "нет пакета requests: pip install requests"
        if not find_spec_ok("PIL"):
            return False, "нет пакета pillow: pip install pillow"
        if not (self.cfg.root() / "generate_video.py").exists():
            return False, "нет generate_video.py в корне проекта"
        return True, ""

    def run(self, ctx: ModuleContext, scenes: list[int] | None = None,
            frame_width: int = 704, frame_height: int = 1280,
            lora_strength: float = 0.9, multi_lora: str = "inpaint",
            inpaint_denoise: float = 1.0, force: bool = False) -> ModuleResult:
        if not ctx.episode_path.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"нет файла эпизода: {ctx.episode_path.name}")
        # кадровый workflow: выбор внутри модуля (пульт) или наследование
        # paths.image_workflow — кэш кадров прогревается тем же файлом,
        # что выберет и видео-контур
        iw_name = self.cfg.module_workflow("image", "image_workflow",
                                           "workflows/image_workflow_api.json")
        iw_path = resolve_workflow_path(ctx.root, iw_name)
        if not iw_path.exists():
            return ModuleResult(False, ModuleStatus.ERROR,
                                f"нет кадрового workflow: {iw_name} (workflows/ или корень)")
        chosen = bool(str(self.cfg.module_args("image")
                          .get("workflow", "") or "").strip())
        self._log(f"кадровый workflow: {iw_name} "
                  + ("(выбор из пульта)" if chosen else "(наследует paths.image_workflow)"))

        if self.is_mock():
            return self._mock(ctx, scenes)

        # движок импортируется в рантайме: он тянет requests (лёгкий),
        # но выше availability() уже закрыла вариант без пакетов
        import generate_video as gv

        gv.COMFY = str(self.cfg.paths.get("comfy_url", "http://127.0.0.1:8188"))

        image_wf = gv.load_workflow(str(iw_path))
        style, negative, sheet = gv.load_visual_config(str(ctx.bible_path))
        iw_hash = gv.stable_hash(json.dumps(image_wf, sort_keys=True,
                                            ensure_ascii=False))
        self._log(f"LoRA-персонажей в bible: {len(sheet)} — мульти-LoRA по layout")
        gv.describe_image_workflow(image_wf)

        ep = ctx.episode_data()
        timing = ctx.timing_data() or {}
        fps = int(timing.get("fps", 24))
        timing_map = {s["scene_number"]: s["dialogue_seconds"]
                      for s in timing.get("scenes", [])}

        frames_dir = ctx.out_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        todo = [s for s in ep["scenes"] if not scenes or s["scene_number"] in scenes]

        rendered = 0
        for s in todo:
            n = s["scene_number"]
            dlg_s = timing_map.get(n, 0.0)
            self._log(f"сцена {n}: стартовые кадры ({s.get('location', '')})")
            try:
                # раскадровка как в generate_video.main(): сцена -> шоты
                shots = None
                if dlg_s > 0:
                    shot_frames = gv.tc.plan_scene_shots(dlg_s, fps=fps)
                    lines = gv.scene_lines(timing, n, s, dlg_s)
                    if len(shot_frames) > 1 and lines:
                        raw = gv.assign_shots(shot_frames, lines, fps)
                        for sh, fr in zip(raw, shot_frames):
                            sh["frames"] = fr
                        shots = gv.plan_framing(s, raw, lines)

                if shots:
                    for si, sh in enumerate(shots):
                        sprefix = gv.make_frame_prefix(n, si)
                        fprompt = gv.build_shot_frame_prompt(s, sh, style, sheet)
                        gv.generate_start_frame(
                            image_wf, iw_hash, fprompt, negative, frames_dir, n,
                            int(frame_width), int(frame_height),
                            gv._shot_scene(s, sh), sheet, style,
                            float(lora_strength), bool(force), int(
                                self.cfg.module_args("video").get("max_wait", 1800)),
                            str(multi_lora), float(inpaint_denoise), prefix=sprefix)
                else:
                    fprompt = gv.build_image_prompt(s, style, sheet)
                    gv.generate_start_frame(
                        image_wf, iw_hash, fprompt, negative, frames_dir, n,
                        int(frame_width), int(frame_height), s, sheet, style,
                        float(lora_strength), bool(force), int(
                            self.cfg.module_args("video").get("max_wait", 1800)),
                        str(multi_lora), float(inpaint_denoise))
                rendered += 1
            except Exception as e:
                return ModuleResult(False, ModuleStatus.ERROR,
                                    f"сцена {n}: ошибка рендера кадра: {e}")

        # счёт кадров, положенных в кэш
        count = sum(1 for p in frames_dir.glob("scene_*.png"))
        self._log(f"готово: сцен обработано {rendered}, png в кэше кадров: {count}")
        return ModuleResult(True, ModuleStatus.DONE,
                            f"стартовые кадры: {rendered} сцен, {count} png в кэше",
                            artifacts={"frames_dir": str(frames_dir)})

    def _mock(self, ctx: ModuleContext, scenes) -> ModuleResult:
        frames_dir = ctx.out_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        ep = ctx.episode_data()
        for s in ep.get("scenes", []):
            if scenes and s["scene_number"] not in scenes:
                continue
            png = frames_dir / f"scene_{s['scene_number']:02d}.png"
            self._mock_png(png, f"S{s['scene_number']} · "
                             f"{s.get('location', '')[:16]}")
            self._log(f"[mock] кадр сцены {s['scene_number']} отрисован (LoRA 0.9)")
        return ModuleResult(True, ModuleStatus.DONE, "[mock] кадры готовы",
                            artifacts={"frames_dir": str(frames_dir)})

    def _mock_png(self, png: Path, txt: str) -> None:
        """Кадр-заглушка — НАСТОЯЩАЯ PNG (ffmpeg): превью в монтажном столе
        редактора не должно быть «битой картинкой». Без ffmpeg/шрифта — хотя бы
        пустой файл (стол сам покажет заглушку «нет превью»)."""
        import subprocess as _sp
        txt = txt.replace("'", "")[:24]      # короткая подпись влезает в 360px
        cmd = ["ffmpeg", "-y", "-f", "lavfi",
               "-i", "color=c=0x233047:s=360x640:d=1",
               "-vf", (f"drawtext=text='{txt}':fontsize=16:fontcolor=white:"
                       "x=(w-text_w)/2:y=(h-text_h)/2"),
               "-frames:v", "1", str(png)]
        try:
            _sp.run(cmd, check=True, capture_output=True)
        except Exception:
            png.touch()
