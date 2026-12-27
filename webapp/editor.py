#!/usr/bin/env python3
"""Монтажный редактор: API сцено-за-сценой работы над эпизодом.

Зачем: пайплайн генерирует серию целиком, но продюсер смотрит монтажный
стол и хочет править ОТДЕЛЬНУЮ сцену: перегенерировать её видео, переписать
диалог, переделать аудио или изменить раскадровку (разбиение на шоты) —
без пересборки всего эпизода.

Контракты:
  * артефакты сцен — output/epNNN/clips/scene_NN.mp4 (по одному на сцену,
    движок уже так пишет) + scene_NN_sII.mp4 по шотам; превью-кадр —
    output/epNNN/frames/scene_NN[_sII].png;
  * планы шотов из редактора — output/epNNN/shot_plan.json; video_module
    подхватывает его автоматически, генератор сверяет суммы кадров к контракту
    timing_core (сумма = чанкам сцены) — синхрон аудио не ломается;
  * правки сценария (диалоги и шоты) сохраняются в epNNN.json с бэкапом;
  * финал пересобирается склейкой готовых клипов сцен (ffmpeg concat) —
    только те сцены, что выбраны, в порядке сценария.

Все тяжёлые операции уходит в раннер (один прогон за раз) — как в пульте.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from pipeline import EventBus, PipelineConfig, PipelineRunner
from pipeline.config import ModuleContext, next_episode_number
from webapp.script_import import import_script


# ---------- тела запросов (на уровне модуля: FastAPI 0.128 + pydantic 2.12
# не распознаёт модели, объявленные внутри фабрики роутера) ----------

class ImportBody(BaseModel):
    text: str
    title: str = ""
    episode_number: int | None = None
    overwrite: bool = False


class SaveSceneBody(BaseModel):
    scene: dict


class SaveMetaBody(BaseModel):
    title: str = ""
    hook: str = ""
    cliffhanger: str = ""
    recap_text: str = ""


class ShotPlanBody(BaseModel):
    scene_number: int
    shots: list[dict]          # [{"frames": int, "kind": str, "subject": str}]


class RegenSceneBody(BaseModel):
    scene_number: int
    what: str = "video"         # video | image | audio | dialogue
    mode: str = ""              # polish | shorten (для dialogue)
    force: bool = False


class AssembleBody(BaseModel):
    scenes: list[int] | None = None    # номера сцен; None = все


class PreviewBody(BaseModel):
    """POST preview — превью-обложка ролика с текстом (заголовок + хук)."""

    text: str
    sub: str = ""
    font_size: int = 56
    scene_number: int | None = None   # базовый кадр сцены; None = первый


def build_editor_router(bus: EventBus, cfg: PipelineConfig,
                        runner: PipelineRunner) -> APIRouter:
    r = APIRouter(prefix="/api/editor")

    # ------------------------------------------------------------- хелперы

    def _ctx(number: int) -> ModuleContext:
        ctx = ModuleContext.for_episode(cfg.root(), int(number))
        if not ctx.episode_path.exists():
            raise HTTPException(404, f"эпизод {number} не найден (episodes/)")
        return ctx

    def _backup_episode(ctx: ModuleContext):
        bdir = cfg.root() / "backups"
        bdir.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        target = bdir / f"ep{ctx.episode_number:03d}_web_{stamp}.json"
        target.write_text(ctx.episode_path.read_text(encoding="utf-8"),
                          encoding="utf-8")
        return target.name

    def _normalize_scene(raw: dict, n: int) -> dict:
        """Сцена из редактора -> канонический вид (поля схемы Scene)."""
        try:
            sub_size = int(raw.get("subtitles_size") or 0)
        except (TypeError, ValueError):
            sub_size = 0
        return {
            "scene_number": int(n),
            "location": str(raw.get("location", "")) or f"локация {n}",
            "time_of_day": str(raw.get("time_of_day", "")) or "день",
            "characters": list(raw.get("characters", []) or []),
            "layout": dict(raw.get("layout") or {}),
            "action": str(raw.get("action", "")) or
                      "действие не описано — заполните в редакторе",
            "dialogue": [
                {"character": str(d.get("character", "?")),
                 "line": str(d.get("line", "")),
                 "emotion": str(d.get("emotion", "нейтрально"))}
                for d in (raw.get("dialogue") or [])
            ],
            "visual_prompt": str(raw.get("visual_prompt", "")) or
                             "cinematic still, 9:16 vertical",
            "shot_notes": str(raw.get("shot_notes", "")) or
                          "средний план, статичная камера",
            # титры сцены: вкл/выкл флажком + размер шрифта (0/None = глобальный)
            "subtitles": bool(raw.get("subtitles", True)),
            "subtitles_size": sub_size if sub_size > 0 else None,
        }

    def _scene(ctx: ModuleContext, n: int) -> dict:
        ep = ctx.episode_data()
        for s in ep.get("scenes", []):
            if int(s.get("scene_number", -1)) == int(n):
                return s
        raise HTTPException(404, f"сцена {n} не найдена")

    def _clips_dir(ctx: ModuleContext) -> Path:
        d = ctx.out_dir / "clips"
        if not d.exists():
            raise HTTPException(404,
                                "нет output/…/clips — сначала запустите видео-контур")
        return d

    def _timing(ctx: ModuleContext) -> dict:
        t = ctx.timing_data()
        if t is None:
            raise HTTPException(404, "нет timing.json — сначала запустите звук")
        return t

    def _busy() -> HTTPException | None:
        if runner.busy():
            return HTTPException(409, "прогон уже идёт — дождитесь или остановите")
        return None

    # --------------------------------------------------------------- импорт

    @r.post("/import")
    def api_import(body: ImportBody):
        """Импорт сценария (текст/JSON) -> новый epNNN.json + разметка сцен."""
        number = body.episode_number or next_episode_number(
            cfg.root() / "story_bible.json")
        ctx = ModuleContext.for_episode(cfg.root(), number)
        if ctx.episode_path.exists() and not body.overwrite:
            raise HTTPException(409,
                                f"эпизод {number} уже есть (ep{number:03d}.json); "
                                "поставьте overwrite=true или выберите номер")
        bible = {}
        bpath = cfg.root() / "story_bible.json"
        if bpath.exists():
            bible = json.loads(bpath.read_text(encoding="utf-8"))
        style_prompt = (bible.get("visual_style", {})
                        .get("style_prompt_en", ""))
        chars = [c.get("name", "") for c in bible.get("characters", [])]
        ep, warns = import_script(body.text, number, title=body.title,
                                  characters=chars, style_prompt=style_prompt)
        if not ep or not ep.get("scenes"):
            raise HTTPException(400, "; ".join(warns) or "не удалось разобрать сценарий")
        # персонажи сцен — поимённо против bible (для LoRA/озвучки важно совпадение)
        known = {c.get("name", "").strip().lower() for c in bible.get("characters", [])}
        if known:
            for s in ep["scenes"]:
                for ch in s.get("characters", []):
                    if ch.strip().lower() not in known:
                        warns.append(f"«{ch}» нет в bible — озвучка/LoRA не найдутся "
                                     f"(сцена {s['scene_number']})")
        ctx.save_episode_data(ep)
        bus.emit("status", "editor",
                 f"импорт сценария: ep{number:03d}, сцен {len(ep['scenes'])}")
        return {"ok": True, "episode_number": number, "scenes": len(ep["scenes"]),
                "warnings": warns}

    # --------------------------------------------------------- данные о сер.

    @r.get("/episodes")
    def api_editor_episodes():
        """Список эпизодов для колонки редактора (лёгкий)."""
        out = []
        eps_dir = cfg.root() / "episodes"
        if eps_dir.exists():
            for p in sorted(eps_dir.glob("ep*.json")):
                num_s = p.stem[2:]
                if not num_s.isdigit():
                    continue
                n = int(num_s)
                ctx = ModuleContext.for_episode(cfg.root(), n)
                try:
                    ep = ctx.episode_data()
                    n_scenes = len(ep.get("scenes", []))
                except Exception:
                    n_scenes = 0
                out.append({
                    "number": n,
                    "title": ep.get("title", "") if n_scenes else "",
                    "scenes": n_scenes,
                    "has_timing": ctx.timing_path.exists(),
                    "has_final": ctx.final_video().exists(),
                    "has_voiced": ctx.voiced_video().exists(),
                })
        return out

    @r.get("/episodes/{number}")
    def api_editor_episode(number: int):
        """Всё для монтажного стола: сцены + шоты + артефакты + хронометраж."""
        ctx = _ctx(number)
        ep = ctx.episode_data()
        timing = ctx.timing_data() or {}
        tmap = {int(s["scene_number"]): s for s in timing.get("scenes", [])}
        lmap: dict[int, list] = {}
        for ln in timing.get("lines", []):
            lmap.setdefault(int(ln.get("scene_number", 0)), []).append(ln)
        shot_plan = {}
        spath = ctx.out_dir / "shot_plan.json"
        if spath.exists():
            try:
                shot_plan = {int(k): v for k, v in
                             json.loads(spath.read_text(encoding="utf-8")).items()}
            except Exception:
                shot_plan = {}
        clips = ctx.out_dir / "clips"
        audio_dir = ctx.out_dir / "audio"
        scenes = []
        for i, s in enumerate(ep.get("scenes", []), 1):
            n = int(s.get("scene_number", i))
            tsc = tmap.get(n)
            # план шотов: сначала из shot_plan.json (пользовательский), иначе —
            # автоплан по числу кадров
            plan = shot_plan.get(n, {})
            shots = []
            if plan.get("shots"):
                for si, sh in enumerate(plan["shots"]):
                    shots.append({
                        "index": si,
                        "frames": sh.get("frames"),
                        "kind": sh.get("kind", ""),
                        "subject": sh.get("subject", ""),
                        "clip": _artifact_url(clips / f"scene_{n:02d}_s{si:02d}.mp4",
                                              ctx),
                        "frame": _artifact_url(
                            ctx.out_dir / "frames" / f"scene_{n:02d}_s{si:02d}.png",
                            ctx),
                    })
            scenes.append({
                "scene_number": n,
                "location": s.get("location", ""),
                "time_of_day": s.get("time_of_day", ""),
                "characters": s.get("characters", []),
                "action": s.get("action", ""),
                "dialogue": s.get("dialogue", []),
                "visual_prompt": s.get("visual_prompt", ""),
                "shot_notes": s.get("shot_notes", ""),
                "clip": _artifact_url(clips / f"scene_{n:02d}.mp4", ctx),
                "frame": _artifact_url(ctx.out_dir / "frames" / f"scene_{n:02d}.png",
                                       ctx),
                # звук диалогов сцены отдельным файлом (плеер в инспекторе)
                "audio": _artifact_url(audio_dir / f"scene_{n:02d}.wav", ctx),
                # титры сцены: флажок вкл/выкл и per-scene размер (None = глобальный)
                "subtitles": bool(s.get("subtitles", True)),
                "subtitles_size": s.get("subtitles_size") or None,
                "shot_clip_urls": [],   # legacy
                "shots": shots,
                "custom_plan": bool(plan.get("shots")),
                "dialogue_seconds": (tsc or {}).get("dialogue_seconds"),
                "start": (tsc or {}).get("start"),
                "end": (tsc or {}).get("end"),
                "lines": lmap.get(n, []),
            })
        return {
            "episode_number": ctx.episode_number,
            "title": ep.get("title", ""),
            "hook": ep.get("hook", ""),
            "cliffhanger": ep.get("cliffhanger", ""),
            "recap_text": ep.get("recap_text", ""),
            "total_seconds": timing.get("total_seconds"),
            "fps": timing.get("fps", 24),
            "final": _artifact_url(ctx.final_video(), ctx),
            "voiced": _artifact_url(ctx.voiced_video(), ctx),
            "srt": _artifact_url(ctx.out_dir / f"episode_{ctx.episode_number:03d}.srt",
                                 ctx),
            "preview": _artifact_url(ctx.out_dir / "preview.png", ctx),
            "has_timing": timing != {},
            "scenes": scenes,
            "busy": runner.busy(),
            "mock": cfg.mock,
        }

    def _artifact_url(path: Path, ctx: ModuleContext) -> str | None:
        if not path.exists():
            return None
        rel = path.resolve().relative_to(cfg.root().resolve())
        return "/api/editor/media/" + rel.as_posix()

    # ------------------------------------------------------------ media

    @r.get("/media/{path:path}")
    def api_media(path: str):
        """Раздача артефактов (mp4/png) с поддержкой Range для плеера.

        Точка входа наружу — только из-под корня проекта и только перечисленные
        типы; relative_to() честно режет выход за корень (../ и соседние
        каталоги с совпадающим префиксом пути).
        """
        root = cfg.root().resolve()
        target = (root / path).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(404, "артефакт не найден")
        if not target.is_file():
            raise HTTPException(404, "артефакт не найден")
        if target.suffix.lower() not in (".mp4", ".png", ".jpg", ".jpeg",
                                         ".wav", ".srt"):
            raise HTTPException(400, "этот тип файла не раздаётся")
        return FileResponse(str(target), filename=target.name)

    # ------------------------------------------------------------- правки

    @r.post("/episodes/{number}/meta")
    def api_save_meta(number: int, body: SaveMetaBody):
        ctx = _ctx(number)
        ep = ctx.episode_data()
        backup = _backup_episode(ctx)
        for k in ("title", "hook", "cliffhanger", "recap_text"):
            if getattr(body, k) is not None:
                ep[k] = getattr(body, k)
        ctx.save_episode_data(ep)
        return {"ok": True, "backup": backup}

    @r.post("/episodes/{number}/scenes/{n}")
    def api_save_scene(number: int, n: int, body: SaveSceneBody):
        """Правка одной сцены (диалоги, локация, action, visual_prompt...)."""
        ctx = _ctx(number)
        ep = ctx.episode_data()
        backup = _backup_episode(ctx)
        found = False
        for i, s in enumerate(ep.get("scenes", [])):
            if int(s.get("scene_number", -1)) == int(n):
                ep["scenes"][i] = _normalize_scene(body.scene, n)
                found = True
                break
        if not found:
            raise HTTPException(404, f"сцена {n} не найдена")
        ctx.save_episode_data(ep)
        bus.emit("status", "editor", f"сцена {n} эпизода {number} сохранена "
                                     f"(бэкап {backup})")
        return {"ok": True, "backup": backup}

    @r.post("/episodes/{number}/shot-plan")
    def api_shot_plan(number: int, body: ShotPlanBody):
        """План шотов сцены из редактора (сводится к контракту суммы кадров)."""
        ctx = _ctx(number)
        timing = _timing(ctx)
        tsc = next((t for t in timing.get("scenes", [])
                    if int(t["scene_number"]) == int(body.scene_number)), None)
        if tsc is None:
            raise HTTPException(404, f"сцена {body.scene_number} нет в timing.json")
        dlg = float(tsc.get("dialogue_seconds", 0.0))
        frames = [int(sh.get("frames", 0) or 1) for sh in body.shots]
        from timing_core import normalize_custom_shots
        fixed, note = normalize_custom_shots(frames, dlg, fps=int(timing.get("fps", 24)))
        if fixed is None:
            raise HTTPException(400, f"план шотов не сходится: {note}")
        spath = ctx.out_dir / "shot_plan.json"
        plan = {}
        if spath.exists():
            try:
                plan = json.loads(spath.read_text(encoding="utf-8"))
            except Exception:
                plan = {}
        plan[str(body.scene_number)] = {
            "shots": [
                {"frames": fixed[i],
                 "kind": ((body.shots[i].get("kind") if i < len(body.shots)
                           else None) or "speaker"),
                 "subject": (body.shots[i].get("subject", "")
                             if i < len(body.shots) else "")}
                for i in range(len(fixed))
            ],
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        spath.parent.mkdir(parents=True, exist_ok=True)
        spath.write_text(json.dumps(plan, ensure_ascii=False, indent=2),
                         encoding="utf-8")
        bus.emit("decision", "editor",
                 f"сцена {body.scene_number}: план {len(fixed)} шотов принят ({note})")
        return {"ok": True, "frames": fixed, "note": note}

    # -------------------------------------------------------- перегенерация

    @r.post("/episodes/{number}/regen")
    def api_regen_scene(number: int, body: RegenSceneBody):
        """Перегенерировать ОДНУ сцену: video | image | audio | dialogue."""
        err = _busy()
        if err:
            raise err
        ctx = _ctx(number)
        n = int(body.scene_number)
        if body.what == "video":
            ok, msg = runner.run_module(
                "video", ctx.episode_number,
                {"scenes": f"{n}", "force": body.force})
        elif body.what == "image":
            ok, msg = runner.run_module(
                "image", ctx.episode_number, {"scenes": [n], "force": body.force})
        elif body.what == "audio":
            ok, msg = runner.run_module(
                "audio", ctx.episode_number, {"force": body.force})
        elif body.what == "dialogue":
            ok, msg = runner.run_module(
                "dialogue", ctx.episode_number,
                {"mode": body.mode or "polish", "scenes": [n]})
        else:
            raise HTTPException(400, f"неизвестный тип: {body.what}")
        if not ok:
            raise HTTPException(409, msg)
        return {"ok": True, "message": msg}

    # ------------------------------------------------------- превью-обложка

    @r.post("/episodes/{number}/preview")
    def api_preview(number: int, body: PreviewBody):
        """Превью-обложка ролика (9:16): кадр сцены + затемнение + текст.

        Текст (заголовок/хук) пишется прямо на обложку — то, что видит
        зритель в ленте до нажатия. База — кадр выбранной сцены (по умолчанию
        первой), при отсутствии кадров — тёмный градиент.
        """
        ctx = _ctx(number)
        frames_dir = ctx.out_dir / "frames"
        base: Path | None = None
        if body.scene_number:
            cand = frames_dir / f"scene_{int(body.scene_number):02d}.png"
            if cand.exists():
                base = cand
        if base is None:
            for p in sorted(frames_dir.glob("scene_*.png")):
                base = p
                break
        out = ctx.out_dir / "preview.png"
        from webapp.preview_render import render_preview
        ok, how = render_preview(base, out, body.text, body.sub,
                                  int(body.font_size))
        if not ok:
            raise HTTPException(500, "превью не отрисовалось: " + how)
        bus.emit("status", "editor",
                 f"превью эпизода {number} собрано ({how}, текст: "
                 f"«{str(body.text)[:40]}…»)")
        return {"ok": True, "preview": _artifact_url(out, ctx),
                "renderer": how, "base_frame": (base.name if base else None)}

    # ------------------------------------------------------------ сборка

    @r.post("/episodes/{number}/assemble")
    def api_assemble(number: int, body: AssembleBody):
        """Пересобрать финал из ГОТОВЫХ клипов сцен (без перегенерации)."""
        err = _busy()
        if err:
            raise err
        ctx = _ctx(number)
        clips_dir = _clips_dir(ctx)
        ep = ctx.episode_data()
        nums = body.scenes
        wanted = nums if nums else [int(s["scene_number"])
                                    for s in ep.get("scenes", [])]
        paths = [clips_dir / f"scene_{int(n):02d}.mp4" for n in wanted]
        missing = [p.name for p in paths if not p.exists()]
        if missing:
            raise HTTPException(400, "нет клипов сцен: " + ", ".join(missing))
        lst = ctx.out_dir / "_concat.txt"
        lst.write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in paths),
                       encoding="utf-8")
        try:
            subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0",
                           "-i", str(lst), "-c:v", "libx264", "-pix_fmt",
                           "yuv420p", "-crf", "18", str(ctx.final_video())],
                           check=True, capture_output=True)
        except subprocess.CalledProcessError as e:
            raise HTTPException(500, "ffmpeg не собрал финал: " +
                                e.stderr.decode(errors="replace")[:400])
        finally:
            lst.unlink(missing_ok=True)
        # озвучка старого финала потеряла актуальность — пересборка монтажёром
        ok, msg = runner.run_module("editor", ctx.episode_number, {"force": True})
        # подождать сборку voiced в потоке, чтобы ответ был про итог
        deadline = time.time() + 120
        while runner.busy() and time.time() < deadline:
            time.sleep(0.3)
        bus.emit("decision", "editor",
                 f"финал эпизода {number} пересобран из клипов "
                 f"({', '.join(map(str, wanted))})")
        return {"ok": True, "message": "финал пересобран; " + msg}

    return r
