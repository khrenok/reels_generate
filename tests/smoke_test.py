#!/usr/bin/env python3
"""Smoke-тест модульного каркаса: запускается БЕЗ движков пайплайна.

    python tests/smoke_test.py

Проверяет:
  1. реестр собирается: 5 модулей + 2 агента, порядок цепи верный;
  2. конфиг: дефолты, merge пользовательских настроек, переключение;
  3. шина событий: доставка подписчику, буфер;
  4. раннер: одиночный прогон модуля сценария в mock-режиме проходит
     цепочку статусов (running -> done) и создаёт артефакт;
  5. полный прогон цепи режиссёра в mock-режиме: сценарий -> озвучка ->
     кадры -> видео -> монтаж, «эпизод собран»;
  6. остановка: stop() выставляет флаг и kill() не падает.

Мок-режим — часть поставки: settings.json -> pipeline.mock=true.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import EventBus, PipelineConfig, PipelineRunner           # noqa: E402
from pipeline.config import ModuleContext                               # noqa: E402

PASS, FAIL = "OK", "FAIL"
RESULTS: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, note: str = ""):
    RESULTS.append((PASS if cond else FAIL, name, note))
    print(f"  [{PASS if cond else FAIL}] {name}" + (f" — {note}" if note else ""))


def fresh_env(mock: bool = True):
    """Раннер на временной папке проекта: движки-скрипты-заглушки + bible."""
    tmp = Path(tempfile.mkdtemp(prefix="reels_smoke_"))
    # заглушки движков, чтобы availability() modules не ругался на их отсутствие
    for name in ("generate_episode.py", "generate_audio.py", "generate_video.py"):
        (tmp / name).write_text("# mock engine stub\n", encoding="utf-8")
    (tmp / "image_workflow_api.json").write_text("{}", encoding="utf-8")
    (tmp / "workflow_api.json").write_text("{}", encoding="utf-8")
    (tmp / "story_bible.json").write_text(
        '{"title":"smoke","characters":[],"current_state":{"last_episode":0,'
        '"open_plotlines":[],"character_states":{},"summaries":[]}}',
        encoding="utf-8")

    cfg = PipelineConfig(tmp / "settings.json")
    cfg.data["pipeline"]["mock"] = mock
    cfg.save()
    bus = EventBus()
    runner = PipelineRunner(bus, cfg)
    return tmp, bus, cfg, runner


def main() -> int:
    print("== 1. реестр модулей ==")
    tmp, bus, cfg, runner = fresh_env()
    ids = sorted(runner.registry.keys())
    check("7 карточек: 5 модулей + режиссёр + монтажёр",
          ids == ["audio", "dialogue", "director", "editor", "image", "script", "video"])
    chain = [m.id for m in sorted(runner.registry.values(), key=lambda m: m.order)]
    check("порядок цепи: director->script->dialogue->audio->image->video->editor",
          chain == ["director", "script", "dialogue", "audio", "image", "video", "editor"])
    agents = [m.id for m in runner.registry.values() if m.kind == "agent"]
    check("агенты в реестре", agents == ["director", "editor"])

    print("== 2. конфигурация ==")
    check("дефолтный лимит серии 190 c", cfg.pipeline["max_episode_seconds"] == 190)
    check("mock-режим включён", cfg.mock is True)
    cfg.set_module("dialogue", enabled=True)
    check("переключение модуля реплик записано в settings.json",
          PipelineConfig(tmp / "settings.json").module_enabled("dialogue") is True)

    print("== 3. шина событий ==")
    got = []
    off = bus.subscribe(lambda ev: got.append(ev))
    bus.emit("decision", "director", "проба шины", extra=1)
    time.sleep(0.05)
    check("событие дошло до подписчика", len(got) == 1 and got[0].kind == "decision")
    off()
    bus.emit("log", "x", "после отписки")
    time.sleep(0.05)
    check("отписка работает", len(got) == 1)
    check("история в буфере", len(bus.tail(10)) >= 2)

    print("== 4. одиночный прогон модуля (mock) ==")
    ok, msg = runner.run_module("script", episode_number=1)
    check("прогон принят", ok, msg)
    for _ in range(100):
        if not runner.busy():
            break
        time.sleep(0.1)
    st = runner.state.module_states.get("script", {})
    check("модуль сценария отработал (done)", st.get("status") == "done",
          str(st))
    ep = tmp / "episodes" / "ep001.json"
    check("мок-артефакт сценария создан", ep.exists())

    print("== 5. полный прогон цепи режиссёра (mock) ==")
    ok, msg = runner.run_pipeline(episode_number=1)
    check("прогон цепи принят", ok, msg)
    deadline = time.time() + 30
    while runner.busy() and time.time() < deadline:
        time.sleep(0.2)
    ctx = ModuleContext.for_episode(tmp, 1)
    check("timing.json создан модулем звука", ctx.timing_path.exists())
    check("кадр-заглушка от кадрового модуля", (ctx.out_dir / "frames").exists())
    check("финальное видео-заглушка", ctx.final_video().exists())
    check("озвученный выпуск-заглушка", ctx.voiced_video().exists())
    check("субтитры-заглушка",
          (ctx.out_dir / "episode_001.srt").exists())
    hist = [h for h in runner.history if h["mode"] == "pipeline"]
    check("история прогона записана", len(hist) >= 1 and hist[-1]["ok"] is True,
          hist[-1]["message"] if hist else "нет истории")

    print("== 6. остановка ==")
    ok, msg = runner.run_module("audio", episode_number=1)
    time.sleep(0.3)
    res = runner.stop()
    check("stop выставлен", res.get("stopped") is True)
    for _ in range(50):
        if not runner.busy():
            break
        time.sleep(0.1)
    check("после остановки раннер свободен", not runner.busy())

    shutil.rmtree(tmp, ignore_errors=True)
    fails = [r for r in RESULTS if r[0] == FAIL]
    print(f"\nИтого: {len(RESULTS) - len(fails)}/{len(RESULTS)} проверок пройдено"
          + (f", провалено: {[f[1] for f in fails]}" if fails else ""))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
