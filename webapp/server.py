#!/usr/bin/env python3
"""Веб-пульт пайплайна: управление, настройки и живой мониторинг.

Запуск (в корне проекта):
    python run_webapp.py                 # http://127.0.0.1:8020
    python run_webapp.py --port 8080

Что здесь есть:
  * REST: состояние модулей, включение/выключение, одиночный «Тест»
    модуля, полный «Прогон» цепи, остановка, настройки (settings.json),
    bible с бэкапом, список эпизодов, логи;
  * REST: модели LLM контуров (/api/models), workflow-ы модулей
    видео/картинок (/api/workflows), титры и фоновая музыка (/api/av);
  * WebSocket /ws: события шины (логи движков, статусы, решения
    режиссёра) летят в консоль пульта в реальном времени;
  * тяжёлые зависимости (ollama/torch/chatterbox) НЕ нужны для старта —
    карточки модулей честно покажут «недоступен: причина».

Архитектура одного прогона: HTTP-поток только дёргает раннер, работа
идёт в фоновом потоке, события бегут через шину — HTTP не блокируется
и на ночных рендерах (даже самых длинных).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from pipeline import EventBus, PipelineConfig, PipelineRunner
from pipeline.config import (ModuleContext, list_episodes,
                            next_episode_number)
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


class WorkflowChoice(BaseModel):
    """POST /api/workflows — выбор workflow-файла модулей видео/картинок.

    Пустая строка = наследовать paths.workflow / paths.image_workflow.
    Выбор хранится в modules.<id>.args.workflow — живёт внутри модуля.
    """

    video: str = ""
    image: str = ""


class AVSettings(BaseModel):
    """POST /api/av — титры и музыка выпуска (общие настройки Монтажёра)."""

    burn: bool | None = None                  # вжигать субтитры
    subtitles_size: int | None = None         # размер шрифта титров, px
    music_enabled: bool | None = None
    music_file: str | None = None
    music_volume: float | None = None


class SettingsReplace(BaseModel):
    content: str


class BibleReplace(BaseModel):
    content: str


class TemplateChoice(BaseModel):
    """POST /api/template — подключить файл шаблона сценария.

    file: имя из списка GET /api/template (копия станет рабочим
    story_bible_template.json); пустая строка = только посмотреть.
    """

    file: str = ""


class TemplateReplace(BaseModel):
    """POST /api/template/save — правка JSON шаблона из пульта."""

    content: str


class EpisodeSave(BaseModel):
    """POST /api/episodes/{n} — ручная правка сценария epNNN.json."""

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


# ------------------------------------------------- workflow-ы (модули)

def _workflow_files() -> list[str]:
    """Workflow-файлы проекта: корень + workflows/ (компакт-наборы фермы)."""
    root = cfg.root()
    names: set[str] = set()
    try:
        for p in root.glob("*workflow*.json"):
            if p.is_file():
                names.add(p.name)
        wf_dir = root / "workflows"
        if wf_dir.is_dir():
            for p in wf_dir.glob("*.json"):
                if p.is_file():
                    names.add("workflows/" + p.name)
    except Exception:
        pass
    return sorted(names)


@app.get("/api/workflows")
def api_workflows_list():
    """Файлы workflow в проекте + текущий выбор модулей видео/картинок."""
    return {
        "files": _workflow_files(),
        "choices": {
            "video": cfg.module_workflow("video", "workflow",
                                        "workflows/workflow_api.json"),
            "image": cfg.module_workflow("image", "image_workflow",
                                        "workflows/image_workflow_api.json"),
        },
        "inherited": {
            "video": str(cfg.paths.get("workflow", "") or ""),
            "image": str(cfg.paths.get("image_workflow", "") or ""),
        },
    }


@app.post("/api/workflows")
def api_workflows_set(body: WorkflowChoice):
    """Выбор workflow внутри модуля: modules.video/image.args.workflow."""
    if runner.busy():
        raise HTTPException(409, "прогон идёт — сначала остановите его")
    known = _workflow_files()
    chosen = {"video": str(body.video or "").strip(),
              "image": str(body.image or "").strip()}
    for module_id, val in chosen.items():
        if val and val not in known:
            raise HTTPException(400,
                                f"workflow-файл «{val}» не найден в проекте "
                                f"(есть: {', '.join(known) or 'никакого'})")
    cfg.set_module("video", args={"workflow": chosen["video"]})
    cfg.set_module("image", args={"workflow": chosen["image"]})
    bus.emit("status", "runner",
             "workflow-ы: " + "; ".join(
                 f"{m}=" + (v or "наследует") for m, v in chosen.items()))
    return {"ok": True, **api_workflows_list()}


# ------------------------------------------------- титры и музыка

def _music_files() -> list[str]:
    """Аудиофайлы для фоновой музыки: корень + music/ (относительно корня)."""
    root = cfg.root()
    names: set[str] = set()
    try:
        for pat in ("*.mp3", "*.wav", "*.ogg", "*.m4a", "*.flac"):
            for p in root.glob(pat):
                if p.is_file():
                    names.add(p.name)
        music_dir = root / "music"
        if music_dir.is_dir():
            for p in music_dir.glob("**/*"):
                if p.is_file() and p.suffix.lower() in (
                        ".mp3", ".wav", ".ogg", ".m4a", ".flac"):
                    names.add("music/" + p.relative_to(music_dir).as_posix())
    except Exception:
        pass
    return sorted(names)


@app.get("/api/av")
def api_av_get():
    """Титры (вжигать/размер) + фоновая музыка выпуска + список треков."""
    return {
        "burn": bool(cfg.pipeline.get("burn_subtitles", True)),
        "subtitles_size": int(cfg.pipeline.get("subtitles_size", 18) or 18),
        "music": cfg.music_settings(),
        "files": _music_files(),
    }


@app.post("/api/av")
def api_av_set(body: AVSettings):
    """Сохранить титры/музыку в settings.json (применяет Монтажёр)."""
    if runner.busy():
        raise HTTPException(409, "прогон идёт — сначала остановите его")
    if body.burn is not None:
        cfg.data["pipeline"]["burn_subtitles"] = bool(body.burn)
    if body.subtitles_size is not None:
        try:
            size = int(body.subtitles_size)
        except (TypeError, ValueError):
            raise HTTPException(400, "размер титров — целое число px")
        if not 8 <= size <= 72:
            raise HTTPException(400, "размер титров вне диапазона 8..72 px")
        cfg.data["pipeline"]["subtitles_size"] = size
    if body.music_enabled is not None or body.music_file is not None \
            or body.music_volume is not None:
        cur = cfg.music_settings()
        enabled = cur["enabled"] if body.music_enabled is None \
            else bool(body.music_enabled)
        file = cur["file"] if body.music_file is None \
            else str(body.music_file or "").strip()
        volume = cur["volume"] if body.music_volume is None \
            else float(body.music_volume)
        if enabled and file and file not in _music_files():
            # не файл из проекта — не блокируем (путь может прийти позже),
            # но честно предупреждаем в шине
            bus.emit("status", "runner",
                     f"фоновая музыка: файл «{file}» сейчас не найден в проекте — "
                     "если не появится, выпуск соберётся без музыки")
        cfg.set_music(enabled, file, volume)
    cfg.save()
    bus.emit("status", "runner", "титры и музыка обновлены: "
             + f"вжигать={bool(cfg.pipeline.get('burn_subtitles', True))}, "
             + f"размер={cfg.pipeline.get('subtitles_size', 18)} px, "
             + ("музыка=" + (cfg.music_settings()["file"] or "—")
                if cfg.music_settings()["enabled"] else "музыка выключена"))
    return {"ok": True, **api_av_get()}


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
    out_files: list[str] = []
    try:
        out_files = sorted(p.relative_to(ctx.out_dir).as_posix()
                           for p in ctx.out_dir.iterdir())
    except Exception:
        pass
    files = {
        "episode": ctx.episode_path.relative_to(ctx.root).as_posix(),
        "timing": (ctx.timing_path.relative_to(ctx.root).as_posix()
                   if ctx.timing_path.exists() else None),
        "final": (ctx.final_video().relative_to(ctx.root).as_posix()
                  if ctx.final_video().exists() else None),
        "voiced": (ctx.voiced_video().relative_to(ctx.root).as_posix()
                   if ctx.voiced_video().exists() else None),
    }
    return {
        "episode": data,
        "timing": timing,
        "has_final": ctx.final_video().exists(),
        "has_voiced": ctx.voiced_video().exists(),
        "files": files,
        "out_files": out_files,
    }


@app.post("/api/episodes/{number}")
def api_episode_save(number: int, body: EpisodeSave):
    """Ручная правка сценария epNNN.json из пульта (с бэкапом в backups/).

    Сценарий — вход каждого модуля (реплики/озвучка/кадры/видео/монтаж):
    после правки перезапустите нужный модуль кнопкой «Тест» на карточке.
    """
    ctx = ModuleContext.for_episode(cfg.root(), number)
    if not ctx.episode_path.exists():
        raise HTTPException(404,
                            f"эпизод {number} не найден: {ctx.episode_path.name}")
    try:
        data = json.loads(body.content)
        if not isinstance(data, dict) or "scenes" not in data:
            raise ValueError("в сценарии нет ключа scenes")
    except (json.JSONDecodeError, ValueError) as e:
        raise HTTPException(400, f"сценарий не сохранён: {e}")
    backup = _backup_file(ctx.episode_path, f"ep{number:03d}")
    ctx.save_episode_data(data)
    bus.emit("status", "runner",
             f"ep{number:03d}.json обновлён из пульта (бэкап: {backup})")
    return {"ok": True}


# ------------------------------------------------- шаблон сценария

def _template_files() -> list[str]:
    """Файлы-шаблоны сценария в корне проекта (*template*.json).

    Рабочий шаблон — story_bible_template.json: его читает generate_episode.py,
    когда рабочей библии нет (или по --reset).
    """
    root = cfg.root()
    names: set[str] = set()
    try:
        for p in root.glob("*template*.json"):
            if p.is_file():
                names.add(p.name)
    except Exception:
        pass
    return sorted(names)


def _backup_file(path: Path, tag: str) -> str:
    """Бэкап JSON-файла перед правкой из пульта: backups/<tag>_web_<ts>.json."""
    backups = cfg.root() / "backups"
    backups.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dst = backups / f"{tag}_web_{stamp}.json"
    dst.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    return str(dst.name)


@app.get("/api/template")
def api_template_get():
    """Текущий шаблон сценария (JSON) + список файлов-шаблонов проекта."""
    path = cfg.root() / "story_bible_template.json"
    content = path.read_text(encoding="utf-8") if path.exists() else ""
    return {
        "file": "story_bible_template.json",
        "exists": path.exists(),
        "content": content,
        "files": _template_files(),
    }


@app.post("/api/template")
def api_template_set(body: TemplateChoice):
    """Подключить файл-шаблон: копия станет рабочим story_bible_template.json.

    Новые эпизоды растут из рабочей библии (story_bible.json), которая
    создаётся копией шаблона при первом прогоне; шаблон — входная точка.
    """
    if runner.busy():
        raise HTTPException(409, "прогон идёт — сначала остановите его")
    chosen = str(body.file or "").strip()
    known = _template_files()
    if chosen and chosen not in known:
        raise HTTPException(400,
                            f"шаблон «{chosen}» не найден в проекте "
                            f"(есть: {', '.join(known) or 'никакого'})")
    if not chosen or chosen == "story_bible_template.json":
        return {"ok": True, "chosen": chosen or "story_bible_template.json"}
    root = cfg.root()
    path = root / "story_bible_template.json"
    if path.exists():
        backup = _backup_file(path, "template")
    else:
        backup = ""
    shutil.copy(root / chosen, path)
    bus.emit("status", "runner",
             f"шаблон сценария подключён: {chosen} → story_bible_template.json"
             + (f" (бэкап: {backup})" if backup else ""))
    return {"ok": True, "chosen": chosen}


@app.post("/api/template/save")
def api_template_save(body: TemplateReplace):
    """Сохранить правку JSON шаблона из пульта (бэкап в backups/)."""
    if runner.busy():
        raise HTTPException(409, "прогон идёт — сначала остановите его")
    path = cfg.root() / "story_bible_template.json"
    try:
        data = json.loads(body.content)
        if not isinstance(data, dict) or "characters" not in data:
            raise ValueError("в шаблоне нет ключа characters")
    except (json.JSONDecodeError, ValueError) as e:
        raise HTTPException(400, f"шаблон не сохранён: {e}")
    backup = _backup_file(path, "template") if path.exists() else ""
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    bus.emit("status", "runner", "story_bible_template.json обновлён из пульта"
             + (f" (бэкап: {backup})" if backup else ""))
    return {"ok": True}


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
