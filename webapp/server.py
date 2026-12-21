#!/usr/bin/env python3
"""Веб-пульт пайплайна: управление, настройки и живой мониторинг.

Запуск (в корне проекта):
    python run_webapp.py                 # http://127.0.0.1:8020
    python run_webapp.py --port 8080

Что здесь есть:
  * REST: состояние модулей, включение/выключение, одиночный «Тест»
    модуля, полный «Прогон» цепи, остановка, настройки (settings.json),
    bible с бэкапом, список эпизодов, логи;
  * WebSocket /ws: события шины (логи движков, статусы, решения
    режиссёра) летят в консоль пульта в реальном времени;
  * тяжёлые зависимости (ollama/torch/chatterbox) НЕ нужны для старта —
    карточки модулей честно покажут «недоступен: причина».

Архитектура одного прогона: HTTP-поток только дёргает раннер, работа
идёт в фоновом потоке, события бегут через шину — HTTP не блокируется
даже на ночных рендерах.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from pipeline import EventBus, PipelineConfig, PipelineRunner
from pipeline.config import list_episodes, next_episode_number
from webapp.editor import build_editor_router

STATIC_DIR = Path(__file__).resolve().parent / "static"

# --- одиночки приложения (создаются один раз на процесс) ---
bus = EventBus()
cfg = PipelineConfig()
runner = PipelineRunner(bus, cfg)
editor_router = build_editor_router(bus, cfg, runner)

# мост поток-раннера -> asyncio-цикл (WS-клиенты)
_LOOP: list = [None]                  # текущий event loop (lifespan)
_WS_QUEUES: list[asyncio.Queue] = []


def _on_event(ev) -> None:
    """Подписчик шины: перекладывает событие в очереди WS-клиентов."""
    loop = _LOOP[0]
    if loop is None:
        return
    payload = ev.to_dict()
    for q in list(_WS_QUEUES):
        try:
            loop.call_soon_threadsafe(q.put_nowait, payload)
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    _LOOP[0] = asyncio.get_running_loop()
    off = bus.subscribe(_on_event)
    yield
    off()
    _LOOP[0] = None


app = FastAPI(title="reels_generate — пульт пайплайна", lifespan=lifespan)
app.include_router(editor_router)


# ------------------------------------------------------------------- модели

class ModuleToggle(BaseModel):
    enabled: bool


class ModuleRunRequest(BaseModel):
    episode_number: int | None = None
    args: dict | None = None


class PipelineStartRequest(BaseModel):
    episode_number: int | None = None
    new_episode: bool = False


class MockToggle(BaseModel):
    """POST /api/mock — переключение демо/боевого режима."""

    mock: bool


class ModelChoice(BaseModel):
    """POST /api/models — выбор модели LLM-контура из пульта.

    contour: script | dialogue; model: имя модели Ollama ('' = наследовать
    paths.model). ollama_url для спелчека по списку установленных.
    """

    contour: str
    model: str
    ollama_url: str | None = None


class ModelChoiceBatch(BaseModel):
    """Пульт шлёт оба контура одним запросом — обрабатываем атомарно."""

    choices: list[ModelChoice]


class SettingsReplace(BaseModel):
    content: str


class BibleReplace(BaseModel):
    content: str


# ------------------------------------------------------------------- API

@app.get("/api/state")
def api_state():
    """Полное состояние: модули, прогон, конфиг, эпизоды.

    Статус карточки модуля берётся из состояния текущего/последнего прогона
    (runner.module_states), а не из статичной meta — пульт видит живое.
    """
    states = runner.state.module_states or {}
    mods = []
    for m in sorted(runner.registry.values(), key=lambda m: m.order):
        d = m.meta()
        st = states.get(m.id)
        if st and st.get("status"):
            d["status"] = st["status"]
            if st.get("message"):
                d["last_message"] = st["message"]
        mods.append(d)
    return {
        "runner": runner.snapshot(),
        "modules": mods,
        "pipeline": cfg.pipeline,
        "paths": cfg.paths,
        "models": cfg.data.get("models", {}),
        "mock": cfg.mock,
        "episodes": list_episodes(cfg.root()),
        "next_episode": _safe_next_episode(),
    }


def _safe_next_episode() -> int | None:
    try:
        return next_episode_number(cfg.root() / "story_bible.json")
    except Exception:
        return None


@app.post("/api/modules/{module_id}/toggle")
def api_toggle(module_id: str, body: ModuleToggle):
    _check_module(module_id)
    cfg.set_module(module_id, enabled=body.enabled)
    bus.emit("status", "runner",
             f"модуль {module_id}: {'включён' if body.enabled else 'выключен'}")
    return {"ok": True, "module": module_id, "enabled": body.enabled}


@app.post("/api/modules/{module_id}/run")
def api_module_run(module_id: str, body: ModuleRunRequest):
    """Одиночный прогон модуля — «Тест» на карточке."""
    _check_module(module_id)
    mod = runner.registry[module_id]
    available, note = mod.availability()
    if not available and not cfg.mock:
        raise HTTPException(400, f"модуль недоступен: {note}")
    ok, msg = runner.run_module(module_id, body.episode_number, body.args or {})
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True, "message": msg}


@app.post("/api/pipeline/start")
def api_pipeline_start(body: PipelineStartRequest):
    ok, msg = runner.run_pipeline(body.episode_number, body.new_episode)
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True, "message": msg}


@app.post("/api/pipeline/stop")
def api_pipeline_stop():
    return runner.stop()


@app.post("/api/mock")
def api_mock_toggle(body: MockToggle):
    """Переключение демо/боевого режима (settings.json: pipeline.mock).

    Смена режима блокируется на время прогона: модули читают флаг при
    запуске, гонка «mock» -> «боевой» среди цепи ломает артефакты.
    """
    if runner.busy():
        raise HTTPException(409, "прогон идёт — сначала остановите его")
    if cfg.mock != body.mock:
        cfg.data["pipeline"]["mock"] = bool(body.mock)
        cfg.save()
    mode_ru = "демо (движки имитируются)" if body.mock else "боевой (реальная генерация)"
    bus.emit("status", "runner", f"режим работы: {mode_ru}")
    return {"ok": True, "mock": cfg.mock}


# ------------------------------------------------------- модели LLM

def _ollama_list(ollama_url: str) -> list[dict]:
    """Установленные модели Ollama (GET /api/tags). Никаких таймаутов в минуту."""
    import urllib.request
    import urllib.error
    url = (ollama_url or str(cfg.paths.get("ollama_url", "")) or
           "http://127.0.0.1:11434").rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data.get("models", []) or []
    except Exception:
        return []          # Ollama не поднят — это норма для пульта без движков


@app.get("/api/models")
def api_models_list():
    """Текущий выбор моделей LLM-контуров + список установленных в Ollama."""
    models = _ollama_list("")
    return {
        "models": {
            "script": {
                "chosen": cfg.llm_model("script"),
                "overridden": cfg.llm_overridden("script"),
            },
            "dialogue": {
                "chosen": cfg.llm_model("dialogue"),
                "overridden": cfg.llm_overridden("dialogue"),
            },
        },
        "overridden_script": cfg.llm_overridden("script"),
        "overridden_dialogue": cfg.llm_overridden("dialogue"),
        "default": str(cfg.paths.get("model", "") or ""),
        "ollama_url": str(cfg.paths.get("ollama_url", "") or ""),
        "installed": [m.get("name", "") for m in models],
        "ollama_up": bool(models),
    }


@app.post("/api/models")
def api_models_set(body: ModelChoiceBatch):
    """Сохранить выбор моделей контуров (script|dialogue) в settings.json.

    Блокируется на время прогона — как и смена режима: движки читают
    модель при старте, менять её под работающим контуром нельзя.
    """
    if runner.busy():
        raise HTTPException(409, "прогон идёт — сначала остановите его")
    for ch in body.choices:
        if ch.contour not in ("script", "dialogue"):
            raise HTTPException(400,
                                f"неизвестный контур: {ch.contour} (script|dialogue)")
        chosen = str(ch.model or "").strip()
        if chosen and ch.ollama_url:
            # не даём сохранить модель, которой нет на сервере (список Ollama)
            names = [m.get("name", "") for m in _ollama_list(ch.ollama_url)]
            if names and chosen not in names:
                raise HTTPException(
                    400, f"модели «{chosen}» нет в Ollama: {', '.join(names[:12])}")
    for ch in body.choices:
        cfg.set_llm_model(ch.contour, str(ch.model or "").strip())
    bus.emit("status", "runner",
             "модели LLM: " + "; ".join(
                 f"{ch.contour}=" + (str(ch.model or "").strip() or "наследует")
                 for ch in body.choices))
    return {"ok": True, **api_models_list()}


@app.get("/api/settings")
def api_settings():
    return cfg.data


@app.post("/api/settings")
def api_settings_replace(body: SettingsReplace):
    try:
        data = json.loads(body.content)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"JSON битый: {e}")
    try:
        unknown = cfg.replace_settings(data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # реестр уже живёт на старых флагах — пересоберём enabled у карточек
    return {"ok": True, "unknown_fields": unknown}


@app.get("/api/bible")
def api_bible():
    path = cfg.root() / "story_bible.json"
    if not path.exists():
        raise HTTPException(404, "story_bible.json не найден")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


@app.post("/api/bible")
def api_bible_replace(body: BibleReplace):
    path = cfg.root() / "story_bible.json"
    try:
        data = json.loads(body.content)
        if not isinstance(data, dict) or "characters" not in data:
            raise ValueError("в bible нет ключа characters")
    except (json.JSONDecodeError, ValueError) as e:
        raise HTTPException(400, f"bible не сохранена: {e}")
    if path.exists():      # бэкап перед перезаписью — как контур 1
        backups = cfg.root() / "backups"
        backups.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        (backups / f"bible_web_{stamp}.json").write_text(
            path.read_text(encoding="utf-8"), encoding="utf-8")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    bus.emit("status", "runner", "story_bible.json обновлён из пульта "
              f"(бэкап: backups/bible_web_{stamp}.json)")
    return {"ok": True}


@app.get("/api/episodes")
def api_episodes():
    return list_episodes(cfg.root())


@app.get("/api/episodes/{number}")
def api_episode(number: int):
    ctx = runner._ctx_for(number)
    if ctx is None or not ctx.episode_path.exists():
        raise HTTPException(404, f"эпизод {number} не найден")
    data = ctx.episode_data()
    timing = ctx.timing_data() or {}
    return {
        "episode": data,
        "timing": timing,
        "has_final": ctx.final_video().exists(),
        "has_voiced": ctx.voiced_video().exists(),
    }


@app.get("/api/logs")
def api_logs(n: int = 300):
    return bus.tail(min(n, 3000))


# ---------------------------------------------------------------- WebSocket

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    _WS_QUEUES.append(q)
    try:
        # первичная пачка истории, чтобы консоль не была пустой
        for ev in bus.tail(80):
            await ws.send_json(ev)
        while True:
            payload = await q.get()
            await ws.send_json(payload)
    except WebSocketDisconnect:
        pass
    finally:
        try:
            _WS_QUEUES.remove(q)
        except ValueError:
            pass


# ------------------------------------------------------------------- ститика

@app.get("/", response_class=HTMLResponse)
def index():
    page = STATIC_DIR / "index.html"
    return HTMLResponse(page.read_text(encoding="utf-8"))


@app.get("/editor", response_class=HTMLResponse)
def editor_page():
    """Монтажный редактор: импорт сценария -> сцены -> шоты -> сборка."""
    page = STATIC_DIR / "editor.html"
    if not page.exists():
        raise HTTPException(500, "нет webapp/static/editor.html")
    return HTMLResponse(page.read_text(encoding="utf-8"))


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _check_module(module_id: str):
    if module_id not in runner.registry:
        raise HTTPException(404, f"неизвестный модуль: {module_id}")


def main():
    """python webapp/server.py — запасной запуск без run_webapp.py."""
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8020)


if __name__ == "__main__":
    main()
