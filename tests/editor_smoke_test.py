#!/usr/bin/env python3
"""Smoke-тест МОНТАЖНОГО РЕДАКТОРА: полный путь продюсера через API.

    python tests/editor_smoke_test.py

Проверяет (всё в mock-режиме, ComfyUI/Ollama/TTS не нужны, но ffmpeg — нужен):
  1. импорт сценария текстом -> epNNN.json, разметка сцен/реплик;
  2. монтажный стол: сцены с локациями/временем, хронометраж;
  3. звуковой контур (mock) -> timing.json;
  4. план шотов сцены через API: суммы кадров сходятся к контракту;
  5. посценный mock-рендер видео: клипы сцен — НАСТОЯЩИЕ mp4 (ffmpeg);
  6. план шотов подхвачен: scene_NN_sII.mp4 на шоты;
  7. сборка финала из клипов сцен + voiced-выпуск;
  8. правка диалогов сцены через API (текст реплики меняется в epNNN.json);
  9. media-раздача артефактов (Range-запрос mp4) и защита от выхода
     за корень проекта (../ и соседние каталоги);
10. кадры-превью сцен в mock — настоящие PNG (ffmpeg), не пустые файлы;
11. доступности стола (fps, список эпизодов);
12. переключение демо/боевого режима (/api/mock): флаг в settings.json,
    событие в шину, блокировка (409) на время прогона;
13. выбор модели LLM для контуров сценария и реплик (/api/models):
    наследование paths.model, сохранение сброс, шина получает события
    «модель сценария/реплик» и детальные логи вызовов модулей;
14. выбор workflow внутри модулей видео/картинок (/api/workflows):
    список файлов, сохранение в modules.*.args.workflow, наследование;
15. титры и музыка (/api/av): вжигать/размер/трек — в settings.json;
16. посценное аудио диалогов (audio/scene_NN.wav) — плеер редактора;
17. титры по-сценам: флажок и размер сцены переживают сохранение;
18. превью-обложка с текстом (POST preview) — настоящая PNG;
19. фоновая музыка подмешивается в voiced в мок-сборке (ffmpeg).

Тест самодостаточен: поднимает FastAPI TestClient на временной папке проекта.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient          # noqa: E402

from pipeline import EventBus, PipelineConfig      # noqa: E402

PASS, FAIL = "OK", "FAIL"
RESULTS: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, note: str = ""):
    RESULTS.append((PASS if cond else FAIL, name, note))
    print(f"  [{PASS if cond else FAIL}] {name}" + (f" — {note}" if note else ""))


SCRIPT = """СЦЕНА 1. МАСТЕРСКАЯ. ВЕЧЕР.
Вера протирает антикварное зеркало, в стекле появляется трещина.

ВЕРА (тревожно): Я три недели реставрировала это зеркало, и вчера в нём не было этой трещины.

СЦЕНА 2. ЗЕРКАЛЬНЫЙ ПЕТЕРБУРГ. НОЧЬ.
Отражение Веры поворачивается первым.

ВЕРА-2 (холодно): Уже поздно, дорогая. Выхода отсюда нет.

СЦЕНА 3. МАСТЕРСКАЯ. УТРО.
Вера просыпается за столом, зеркало цело.
"""


def build_app(tmp: Path):
    """Приложение на временной папке: движки-заглушки, bible, mock=true.

    Возвращает (app, cfg, bus, runner): тесту нужен и сам раннер для
    запуска цепи (HTTP-пульт здесь не поднимаем — редактор использует те же
    методы runner.run_module, что и пульт).
    """
    for name in ("generate_episode.py", "generate_audio.py", "generate_video.py"):
        (tmp / name).write_text("# mock engine stub\n", encoding="utf-8")
    (tmp / "image_workflow_api.json").write_text("{}", encoding="utf-8")
    (tmp / "workflow_api.json").write_text("{}", encoding="utf-8")
    (tmp / "workflow_alt.json").write_text("{}", encoding="utf-8")   # выбор из пульта
    (tmp / "story_bible.json").write_text(json.dumps({
        "title": "smoke", "language": "ru",
        "visual_style": {"style_prompt_en": "photorealistic, cinematic"},
        "characters": [
            {"name": "Вера", "voice": {"speaker": "kseniya"}},
            {"name": "ВЕРА-2", "voice": {"speaker": "aidar"}},
        ],
        "current_state": {"last_episode": 0, "open_plotlines": [],
                          "character_states": {}, "summaries": []},
    }, ensure_ascii=False), encoding="utf-8")
    cfg = PipelineConfig(tmp / "settings.json")
    cfg.data["pipeline"]["mock"] = True
    cfg.save()

    from webapp.editor import build_editor_router
    from pipeline import PipelineRunner

    bus = EventBus()
    runner = PipelineRunner(bus, cfg)
    from contextlib import asynccontextmanager
    from fastapi import FastAPI

    @asynccontextmanager
    async def lifespan(a):
        yield

    app = FastAPI(lifespan=lifespan)
    app.include_router(build_editor_router(bus, cfg, runner))
    return app, cfg, bus, runner


def main() -> int:
    if not shutil.which("ffmpeg"):
        print("нет ffmpeg — smoke-тест редактора невозможен в этой среде")
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="reels_editor_"))
    app, cfg, srv_bus, runner = build_app(tmp)
    c = TestClient(app)

    print("== 1. импорт сценария ==")
    r = c.post("/api/editor/import", json={
        "text": SCRIPT, "title": "Трещина изнутри"})
    check("POST /api/editor/import -> 200", r.status_code == 200, r.text[:200])
    imp = r.json()
    num = imp["episode_number"]
    check("сцен разбито: 3", imp["scenes"] == 3, f"got {imp['scenes']}")
    check("эпизод создан: ep001.json",
          (tmp / "episodes" / "ep001.json").exists())
    warn_txt = " ".join(imp.get("warnings", []))
    check("говорящие сверены с bible",
          "нет в bible" not in warn_txt, warn_txt[:120])

    print("== 2. монтажный стол ==")
    r = c.get(f"/api/editor/episodes/{num}")
    check("GET эпизод -> 200", r.status_code == 200)
    d = r.json()
    check("сцены на столе: 3", len(d["scenes"]) == 3)
    check("локация сцены 1 разобрана",
          d["scenes"][0]["location"].strip().upper().startswith("МАСТЕРСКАЯ"),
          d["scenes"][0]["location"])
    check("время суток сцены 2 = ночь",
          d["scenes"][1]["time_of_day"] == "ночь", d["scenes"][1]["time_of_day"])
    check("реплики с эмоциями",
          d["scenes"][0]["dialogue"][0]["emotion"] == "тревожно")

    print("== 3. звуковой контур (mock timing) ==")
    # прогон цепи запускаем самим раннером (HTTP пульта здесь не поднят;
    # редактор зовёт те же runner.run_module)
    ok, msg = runner.run_pipeline(episode_number=num)
    check("прогон цепи запущен", ok, msg)
    _wait_runner(runner, note="цепь эпизода")

    print("== 4. план шотов ==")
    # длина сцены 1 из timing.json -> требуемая сумма кадров
    timing = json.loads((tmp / "output" / "ep001" / "timing.json").read_text())
    t1 = next(s for s in timing["scenes"] if s["scene_number"] == 1)
    import timing_core as tc
    need = sum(tc.plan_scene_chunks(t1["dialogue_seconds"], fps=24))
    plan = [{"frames": 80, "kind": "two_shot", "subject": ""},
            {"frames": 60, "kind": "speaker", "subject": "Вера"},
            {"frames": 60, "kind": "closeup", "subject": "Вера"}]
    r = c.post(f"/api/editor/episodes/{num}/shot-plan",
               json={"scene_number": 1, "shots": plan})
    check("план шотов принят", r.status_code == 200, r.text[:160])
    got = r.json()["frames"]
    check("сумма кадров = контракту", sum(got) == need, f"{got} vs {need}")
    sp = json.loads((tmp / "output" / "ep001" / "shot_plan.json").read_text())
    check("shot_plan.json записан с видами шотов",
          sp["1"]["shots"][0]["kind"] == "two_shot")

    print("== 5. посценный рендер видео (mock, но mp4 настоящие) ==")
    r = c.post(f"/api/editor/episodes/{num}/regen",
               json={"scene_number": 1, "what": "video", "force": True})
    check("regen video сцены 1 запущен", r.status_code == 200, r.text[:160])
    _wait_runner(runner, note="видео сцены 1")
    clip1 = tmp / "output" / "ep001" / "clips" / "scene_01.mp4"
    check("клип сцены 1 существует", clip1.exists() and clip1.stat().st_size > 0,
          f"{clip1.stat().st_size if clip1.exists() else 0} bytes")
    # шоты: клипы scene_01_s00.mp4 и т.п.
    shot_clip = tmp / "output" / "ep001" / "clips" / "scene_01_s00.mp4"
    check("клип ШОТА сцены 1 существует", shot_clip.exists() and
          shot_clip.stat().st_size > 0)
    # рендер остальных сцен
    for n in (2, 3):
        r = c.post(f"/api/editor/episodes/{num}/regen",
                   json={"scene_number": n, "what": "video"})
        _wait_runner(runner, note=f"видео сцены {n}")

    print("== 6. правка диалога ==")
    r = c.get(f"/api/editor/episodes/{num}")
    scene1 = r.json()["scenes"][0]
    scene1["dialogue"][0]["line"] = "Правка из монтажного редактора: реплика новая."
    r = c.post(f"/api/editor/episodes/{num}/scenes/1", json={"scene": scene1})
    check("правка сцены сохранена", r.status_code == 200)
    ep = json.loads((tmp / "episodes" / "ep001.json").read_text())
    check("новая реплика в ep001.json",
          ep["scenes"][0]["dialogue"][0]["line"].startswith("Правка из монтажного"))
    check("бэкап сценария создан",
          len(list((tmp / "backups").glob("ep001_web_*.json"))) >= 1)

    print("== 7. сборка финала из клипов ==")
    r = c.post(f"/api/editor/episodes/{num}/assemble", json={})
    check("сборка финала -> 200", r.status_code == 200, r.text[:200])
    final = tmp / "output" / "ep001" / "episode_001_final.mp4"
    voiced = tmp / "output" / "ep001" / "episode_001_voiced.mp4"
    check("финальный mp4 собран", final.exists() and final.stat().st_size > 1000)
    check("voiced-выпуск собран", voiced.exists() and voiced.stat().st_size > 1000)
    srt = tmp / "output" / "ep001" / "episode_001.srt"
    check("субтитры .srt рядом", srt.exists() and "1" in srt.read_text()[:20])

    print("== 8. media-раздача ==")
    r = c.get("/api/editor/media/output/ep001/clips/scene_01.mp4",
              headers={"Range": "bytes=0-1023"})
    check("mp4 отдаётся с Range", r.status_code in (200, 206),
          f"{r.status_code}, {len(r.content)} bytes")

    print("== 9. кадры-превью (mock PNG настоящие) ==")
    r = c.post(f"/api/editor/episodes/{num}/regen",
               json={"scene_number": 2, "what": "image"})
    check("regen image запущен", r.status_code == 200, r.text[:120])
    _wait_runner(runner, note="кадры сцены 2")
    png = tmp / "output" / "ep001" / "frames" / "scene_02.png"
    ok_png = png.exists() and png.stat().st_size > 500 and \
        png.read_bytes()[:4] == b"\x89PNG"
    check("превью — настоящая PNG (не пустой файл)", ok_png,
          f"{png.stat().st_size if png.exists() else 0} bytes")

    print("== 10. защита media от выхода за корень ==")
    sib = tmp.parent / (tmp.name + "_sib")          # соседний каталог с тем же префиксом
    sib.mkdir(exist_ok=True)
    (sib / "evil.png").write_bytes(b"\x89PNG not allowed")
    r = c.get(f"/api/editor/media/%2e%2e/{sib.name}/evil.png")
    check("../ и соседние каталоги не раздаются", r.status_code == 404,
          f"{r.status_code} (должен быть 404)")
    r = c.get("/api/editor/media/output/ep001/shot_plan.json")
    check("неразрешённые типы не раздаются", r.status_code in (400, 404),
          f"{r.status_code}")
    shutil.rmtree(sib, ignore_errors=True)

    print("== 11. доступности ==")
    r = c.get(f"/api/editor/episodes/{num}")
    check("fps в ответе стола", r.json().get("fps") == 24,
          str(r.json().get("fps")))
    r = c.get("/api/editor/episodes")
    check("список эпизодов редактора", r.status_code == 200 and
          any(e["number"] == num for e in r.json()))

    print("== 12. переключение демо/боевого режима (api сервера) ==")
    # /api/mock живёт в webapp.server: проверяем на отдельном TestClient,
    # чтобы не поднимать весь пульт в этом тесте
    from webapp.server import app as pult_app
    from unittest.mock import patch
    with patch("webapp.server.cfg", cfg), patch("webapp.server.runner", runner), \
            patch("webapp.server.bus", srv_bus):
        pc = TestClient(pult_app)
        r = pc.get("/api/state")
        check("GET /api/state -> 200 (режим виден)", r.status_code == 200 and
              r.json().get("mock") is True)
        r = pc.post("/api/mock", json={"mock": False})
        check("POST /api/mock {mock:false} -> 200", r.status_code == 200,
              r.text[:120])
        check("settings.json: pipeline.mock=false (боевой)",
              cfg.mock is False and
              json.loads((tmp / "settings.json").read_text())["pipeline"]["mock"]
              is False)
        r = pc.post("/api/mock", json={"mock": True})
        check("POST /api/mock {mock:true} -> возврат в демо",
              r.status_code == 200 and r.json().get("mock") is True)
        check("событие о смене режима улетело в шину",
              any("режим работы" in str(e.get("message", ""))
                  for e in srv_bus.tail(20)))
        # во время прогона менять режим нельзя
        ok, msg = runner.run_module("script", episode_number=num)
        if ok:
            r = pc.post("/api/mock", json={"mock": False})
            check("переключение во время прогона -> 409", r.status_code == 409,
                  f"{r.status_code}")
            _wait_runner(runner, note="блокировка смены режима")
        else:
            check("переключение во время прогона -> 409 (прогон не стартовал)",
                  False, msg)

    print("== 13. выбор модели LLM (сценарий / реплики) ==")
    from webapp.server import app as pult_app
    from unittest.mock import patch
    with patch("webapp.server.cfg", cfg), patch("webapp.server.runner", runner), \
            patch("webapp.server.bus", srv_bus):
        pc = TestClient(pult_app)
        r = pc.get("/api/models")
        check("GET /api/models -> 200", r.status_code == 200, r.text[:160])
        m = r.json()
        check("наследование по умолчанию (overridden=false)",
              m["models"]["script"]["overridden"] is False and
              m["models"]["dialogue"]["overridden"] is False)
        check("chosen = paths.model при наследовании",
              m["models"]["script"]["chosen"] ==
              cfg.paths.get("model", "t-tech/T-pro-it-2.1:q4_K_M"))
        # Ollama в среде теста не поднят — список пуст, но эндпоинт живой
        check("Ollama не поднят -> installed=[], ollama_up=false (не ошибка)",
              m["installed"] == [] and m["ollama_up"] is False)

        r = pc.post("/api/models", json={"choices": [
            {"contour": "script", "model": "qwen3:32b"},
            {"contour": "dialogue", "model": "qwen3:30b-a3b"},
        ]})
        check("POST /api/models (оба контура) -> 200", r.status_code == 200,
              r.text[:160])
        m = r.json()
        check("модель сценария сохранена и видна",
              m["models"]["script"]["chosen"] == "qwen3:32b")
        check("модель реплик сохранена и видна",
              m["models"]["dialogue"]["chosen"] == "qwen3:30b-a3b")
        saved = json.loads((tmp / "settings.json").read_text(encoding="utf-8"))
        check("settings.json: models.script/dialogue записаны",
              saved.get("models", {}).get("script") == "qwen3:32b" and
              saved.get("models", {}).get("dialogue") == "qwen3:30b-a3b")
        check("событие о смене моделей улетело в шину",
              any("модели LLM" in str(e.get("message", ""))
                  for e in srv_bus.tail(20)))

        r = pc.post("/api/models", json={"choices": [
            {"contour": "script", "model": ""},
        ]})
        check("сброс контура на наследование -> 200", r.status_code == 200)
        m = r.json()
        check("после сброса: script наследует, dialogue остаётся",
              m["models"]["script"]["overridden"] is False and
              m["models"]["dialogue"]["chosen"] == "qwen3:30b-a3b")
        r = pc.post("/api/models", json={"choices": [
            {"contour": "bogus", "model": "x"}]})
        check("неизвестный контур -> 400", r.status_code == 400)
        # регрессия «выбор модели не сохранялся»: пульт слал голый массив
        # вместо {choices: [...]} -> 422 и рисовал в полях булево overridden
        r = pc.post("/api/models", json=[{"contour": "dialogue", "model": "x"}])
        check("голый массив вместо {choices} -> 422 (форма строгая)",
              r.status_code == 422)
        idx = (Path(__file__).resolve().parent.parent / "webapp" / "static" /
               "index.html").read_text(encoding="utf-8")
        check("index.html: POST /api/models шлёт {choices: [...]}",
              '"/api/models", "POST", {choices:' in idx)
        check("index.html: в поля — имя модели (chosen), не булево overridden",
              'MODELS.models.script.overridden ? MODELS.models.script.chosen : ""'
              in idx)
        ed = (Path(__file__).resolve().parent.parent / "webapp" / "static" /
              "editor.html").read_text(encoding="utf-8")
        check("editor.html: бейдж LLM резолвит наследование (paths.model)",
              "st.models.script || def" in ed)
        # модели применяются: контур реплик в mock прогоне логирует выбранную модель
        ok, msg = runner.run_module("dialogue", episode_number=num,
                                    args={"mode": "polish", "scenes": [1]})
        if ok:
            _wait_runner(runner, note="прогон реплик с выбранной моделью")
            check("детальный лог: модель реплик в шине",
                  any("модель реплик" in str(e.get("message", ""))
                      for e in srv_bus.tail(60)))
        else:
            check("детальный лог: модель реплик в шине (прогон не стартовал)",
                  False, msg)
        # и контур сценария логирует модель
        ok, msg = runner.run_module("script", episode_number=num)
        if ok:
            _wait_runner(runner, note="прогон сценария с моделью")
            check("детальный лог: модель сценария в шине (решение)",
                  any("модель сценария" in str(e.get("message", ""))
                      for e in srv_bus.tail(80)))
        else:
            check("детальный лог: модель сценария в шине (прогон не стартовал)",
                  False, msg)
        check("детальный лог: вызовы модулей с аргументами в шине",
              any("вызов модуля" in str(e.get("message", ""))
                  for e in srv_bus.tail(120)))

    print("== 14. выбор workflow внутри модулей (видео/картинки) ==")
    from webapp.server import app as pult_app
    from unittest.mock import patch
    with patch("webapp.server.cfg", cfg), patch("webapp.server.runner", runner), \
            patch("webapp.server.bus", srv_bus):
        pc = TestClient(pult_app)
        r = pc.get("/api/workflows")
        check("GET /api/workflows -> 200, файлы найдены", r.status_code == 200 and
              "workflow_alt.json" in r.json()["files"], r.text[:160])
        check("по умолчанию — наследование paths.*",
              r.json()["choices"]["video"] == "workflows/workflow_api.json")
        r = pc.post("/api/workflows", json={
            "video": "workflow_alt.json", "image": "image_workflow_api.json"})
        check("POST выбор workflow (внутри модулей) -> 200", r.status_code == 200,
              r.text[:160])
        check("выбор сохранился и виден",
              r.json()["choices"]["video"] == "workflow_alt.json")
        saved = json.loads((tmp / "settings.json").read_text(encoding="utf-8"))
        check("settings.json: modules.video.args.workflow записан",
              saved["modules"]["video"]["args"]["workflow"] == "workflow_alt.json")
        r = pc.post("/api/workflows", json={"video": "nope.json", "image": ""})
        check("несуществующий workflow -> 400", r.status_code == 400,
              f"{r.status_code}")
        # модуль реально использует выбранный файл — детальный лог в шине
        ok, msg = runner.run_module("video", episode_number=num,
                                    args={"scenes": "1"})
        if ok:
            _wait_runner(runner, note="видео с выбранным workflow")
            check("видео-контур логирует выбранный workflow",
                  any("видео-workflow: workflow_alt.json" in str(e.get("message", ""))
                      for e in srv_bus.tail(60)))
        else:
            check("видео-контур логирует выбранный workflow (не стартовал)",
                  False, msg)
        ok, msg = runner.run_module("image", episode_number=num, args={"scenes": [1]})
        if ok:
            _wait_runner(runner, note="кадры с выбранным workflow")
            check("кадровый контур логирует выбранный workflow",
                  any("кадровый workflow: image_workflow_api.json" in str(e.get("message", ""))
                      for e in srv_bus.tail(60)))
        else:
            check("кадровый контур логирует выбранный workflow (не стартовал)",
                  False, msg)
        # вернуть наследование — не влиять на дальнейшие проверки
        pc.post("/api/workflows", json={"video": "", "image": ""})

    print("== 15. титры и музыка (/api/av) ==")
    # настоящий трек для мок-микша музыки в voiced
    music_dir = tmp / "music"
    music_dir.mkdir(exist_ok=True)
    import subprocess as _sp
    _sp.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
             str(music_dir / "track.wav")], check=True, capture_output=True)
    from webapp.server import app as pult_app
    from unittest.mock import patch
    with patch("webapp.server.cfg", cfg), patch("webapp.server.runner", runner), \
            patch("webapp.server.bus", srv_bus):
        pc = TestClient(pult_app)
        r = pc.get("/api/av")
        check("GET /api/av -> 200 (титры/музыка/список треков)",
              r.status_code == 200 and r.json()["subtitles_size"] == 18 and
              "music/track.wav" in r.json()["files"], r.text[:160])
        r = pc.post("/api/av", json={
            "burn": True, "subtitles_size": 24,
            "music_enabled": True, "music_file": "music/track.wav",
            "music_volume": 0.35})
        check("POST /api/av (титры+музыка) -> 200", r.status_code == 200,
              r.text[:160])
        check("настройки применились: размер 24, трек и громкость",
              r.json()["subtitles_size"] == 24 and
              r.json()["music"]["file"] == "music/track.wav" and
              abs(r.json()["music"]["volume"] - 0.35) < 1e-6)
        saved = json.loads((tmp / "settings.json").read_text(encoding="utf-8"))
        check("settings.json: burn/размер/музыка записаны",
              saved["pipeline"]["subtitles_size"] == 24 and
              saved["music"]["file"] == "music/track.wav")
        r = pc.post("/api/av", json={"subtitles_size": 500})
        check("размер титров вне диапазона -> 400", r.status_code == 400,
              f"{r.status_code}")

    print("== 16. посценное аудио диалогов (плеер редактора) ==")
    wav1 = tmp / "output" / "ep001" / "audio" / "scene_01.wav"
    check("audio/scene_01.wav собран звуковым контуром",
          wav1.exists() and wav1.stat().st_size > 100,
          f"{wav1.stat().st_size if wav1.exists() else 0} bytes")
    r = c.get(f"/api/editor/episodes/{num}")
    check("сцена отдаёт ссылку на аудио диалогов",
          (r.json()["scenes"][0].get("audio") or "").endswith("audio/scene_01.wav"))
    r = c.get("/api/editor/media/output/ep001/audio/scene_01.wav")
    check("wav раздаётся (200)", r.status_code == 200 and len(r.content) > 100,
          f"{r.status_code}")

    print("== 17. титры по-сценам: флажок + размер переживают сохранение ==")
    r = c.get(f"/api/editor/episodes/{num}")
    scene1 = r.json()["scenes"][0]
    scene1["subtitles"] = False
    scene1["subtitles_size"] = 28
    r = c.post(f"/api/editor/episodes/{num}/scenes/1", json={"scene": scene1})
    check("сцена с настройками титров сохранена", r.status_code == 200)
    ep = json.loads((tmp / "episodes" / "ep001.json").read_text(encoding="utf-8"))
    saved_scene = next(s for s in ep["scenes"] if s["scene_number"] == 1)
    check("ep001.json: флажок титров сцены выключен",
          saved_scene.get("subtitles") is False)
    check("ep001.json: размер титров сцены записан",
          saved_scene.get("subtitles_size") == 28)
    # вернуть титры — финальные проверки не должны зависеть от выключенных
    scene1["subtitles"] = True
    c.post(f"/api/editor/episodes/{num}/scenes/1", json={"scene": scene1})

    print("== 18. превью-обложка с текстом ==")
    r = c.post(f"/api/editor/episodes/{num}/preview",
               json={"text": "Трещина изнутри", "sub": "финал сезона",
                     "font_size": 56})
    check("POST preview -> 200", r.status_code == 200, r.text[:200])
    pv = tmp / "output" / "ep001" / "preview.png"
    ok_png = pv.exists() and pv.stat().st_size > 500 and \
        pv.read_bytes()[:4] == b"\x89PNG"
    check("превью — настоящая PNG с текстом", ok_png,
          f"{pv.stat().st_size if pv.exists() else 0} bytes, {r.json().get('renderer')}")
    check("превью отдаётся через media", r.json().get("preview", "").endswith(
        "preview.png"))
    r = c.get("/api/editor/media/output/ep001/preview.png")
    check("PNG превью раздаётся (200)", r.status_code == 200 and
          r.content[:4] == b"\x89PNG")

    print("== 19. фоновая музыка в voiced (мок-микш ffmpeg) ==")
    ok, msg = runner.run_module("editor", episode_number=num, args={"force": True})
    if ok:
        _wait_runner(runner, note="монтажёр с музыкой")
        check("музыка подмешана в voiced (событие)",
              any("музыка подмешана" in str(e.get("message", ""))
                  for e in srv_bus.tail(40)))
        voiced = tmp / "output" / "ep001" / "episode_001_voiced.mp4"
        check("voiced с музыкой собран", voiced.exists() and
              voiced.stat().st_size > 1000)
    else:
        check("музыка подмешана в voiced (прогон не стартовал)", False, msg)
    # музыку выключить — не влиять на повторные прогоны тестов
    from webapp.server import app as pult_app2
    with patch("webapp.server.cfg", cfg), patch("webapp.server.runner", runner), \
            patch("webapp.server.bus", srv_bus):
        TestClient(pult_app2).post("/api/av", json={"music_enabled": False})

    failed = [x for x in RESULTS if x[0] == FAIL]
    print(f"\nИтог: {len(RESULTS) - len(failed)}/{len(RESULTS)} проверок прошло")
    shutil.rmtree(tmp, ignore_errors=True)
    return 1 if failed else 0


def _wait_runner(runner, timeout: float = 180.0, note: str = ""):
    """Ждём завершения прогона раннера (все модули в потоке)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.5)
        if not runner.busy():
            return
    print(f"  (таймаут ожидания прогона: {note})")


if __name__ == "__main__":
    sys.exit(main())
