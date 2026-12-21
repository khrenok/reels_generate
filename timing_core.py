#!/usr/bin/env python3
"""
timing_core.py — ЕДИНАЯ математика длительностей для generate_video.py и generate_audio.py.

ЗАЧЕМ ЭТОТ ФАЙЛ СУЩЕСТВУЕТ
Раньше формула «диалоги -> длительность сцены» была скопирована в оба скрипта, а лимит
Wan в 241 кадр (~10 с) молча обрезал длинные сцены: озвучка перетекала на кадры соседней
сцены, а ffmpeg -shortest обрезал финал эпизода. Синхронизация держалась на честном слове
«формулы одинаковые».

КАК ТЕПЕРЬ
Сцена НЕ ограничена 10 секундами: она рендерится НЕСКОЛЬКИМИ ЧАНКАМИ с I2V-сшивкой
(последний кадр чанка N становится стартовым кадром чанка N+1). Оба скрипта считают
длительности ТОЛЬКО через этот модуль, поэтому аудио-таймлайн всегда совпадает с видео.

Формат серии: 2-3 минуты (цель ~150 с, ~5-7 сцен по 20-35 с, раскадровка шотами).

Правила разбиения:
  - один чанк: 49-241 кадра при 24 fps (2-10 с), целевая длина ~9 с;
  - число кадров чанка — вида 4n+1 (требование Wan);
  - сумма кадров сцены гарантирует покрытие dialogue_seconds + SCENE_PAD_SECONDS;
  - dialogue_seconds округляется до 2 знаков ВНУТРИ функций — тайминги совпадают,
    даже если один скрипт передал число из timing.json, а другой посчитал сам.
"""

import math

FPS_DEFAULT = 24            # Wan 2.2 TI2V-5B — нативные 24 fps (модельная карта: 720P @ 24fps)
MIN_CHUNK_FRAMES = 49       # минимальная длина генерации Wan (4n+1) ≈ 2.0 с
MAX_CHUNK_FRAMES = 241      # максимальная длина генерации Wan (4n+1) ≈ 10.0 с
CHUNK_TARGET_SECONDS = 9.0  # целевая длина одного чанка; 9 с -> до 217 кадров, с запасом до 241
SCENE_PAD_SECONDS = 1.0     # запас на вступ/затухание действия вокруг реплик (было 0.7)
MIN_SCENE_SECONDS = 2.0     # сцена совсем без диалогов всё равно длится ~2 с
PAUSE_BETWEEN_LINES = 0.45  # сек паузы между репликами ВНУТРИ сцены (общая с generate_audio)
SCENE_START_PAD = 0.3       # сек от начала сцены до первой реплики

# Раскадровка (шоты вместо длинных чанков): каждая часть — ОТДЕЛЬНАЯ генерация
# I2V от свежего стартового кадра, переходы между частями = монтажные склейки.
SHOT_MAX_FRAMES = 121       # целевой максимум шота (4n+1) ≈ 5.0 c
MIN_SHOT_FRAMES = 49        # минимум шота (4n+1) ≈ 2.0 c (тот же минимум, что у чанка)

# Мягкие ориентиры формата (для предупреждений, не жёсткие лимиты рендера)
EPISODE_TARGET_SECONDS = 150    # цель серии — 2,5 минуты (коридор 2-3 минуты)
EPISODE_MAX_SECONDS = 190       # потолок серии с учётом запасов на стыки сцен (синхронен start.ps1)
SCENE_SOFT_MAX_SECONDS = 40     # сцена заметно длиннее — стоит разбить в сценарии (рендерится шотами)


def plan_scene_chunks(dialogue_seconds: float, fps: int = FPS_DEFAULT) -> list[int]:
    """Длины чанков сцены в кадрах: список из 4n+1, каждый в [49, 241].

    Гарантия: sum(chunks) / fps >= dialogue_seconds + SCENE_PAD_SECONDS
    (либо MIN_SCENE_SECONDS для сцен без реплик).

    Эту функцию вызывают ОБА скрипта с одинаковыми аргументами —
    длительность сцены в аудио-таймлайне равна длительности в видео.
    """
    d = round(float(dialogue_seconds), 2)  # округление — часть контракта синхронизации
    need = d + SCENE_PAD_SECONDS
    need_frames = max(need * fps, MIN_SCENE_SECONDS * fps)

    # сколько чанков нужно: целевой чанк ~9 с (кламп на 241 кадра не должен срабатывать)
    k = max(1, math.ceil(need_frames / (CHUNK_TARGET_SECONDS * fps)))
    target = need_frames / k

    chunks = []
    for _ in range(k):
        f = 4 * math.ceil(max(target - 1, 0) / 4) + 1   # вверх до формы 4n+1
        chunks.append(max(MIN_CHUNK_FRAMES, min(f, MAX_CHUNK_FRAMES)))

    # страховка: если из-за клампов суммарно не хватает — добавляем полные чанки
    while sum(chunks) < need_frames:
        chunks.append(MAX_CHUNK_FRAMES)
    return chunks


def plan_scene_shots(dialogue_seconds: float, fps: int = FPS_DEFAULT) -> list[int]:
    """Длины ШОТОВ сцены в кадрах — раскадровка диалогов вместо сшивки длинных чанков.

    Отличие от plan_scene_chunks: каждое число — отдельная I2V-генерация от
    СВЕЖЕГО стартового кадра (не от последнего кадра предыдущей части), поэтому
    дрейф персонажа между кусками не накапливается, а смена куска = смена плана
    камеры (монтаж), а не «доехавшая» картинка.

    Контракт синхронизации НЕ меняется: сумма шотов равна сумме чанков той же
    сцены (аудио-таймлайн общий). Все части вида 4n+1; сначала ищется разложение
    в [49, 121]; если для данной суммы его не существует (арифметика 4n+1 это
    исключает примерно для 1 суммы из 20) — разложение в [49, 241], худший шот
    5-10 c, что всё равно лучше сшитого чанка: сшивки нет вовсе."""
    chunks = plan_scene_chunks(dialogue_seconds, fps)
    total, k = sum(chunks), len(chunks)
    if k == 1:
        return [total]                      # короткая сцена = один шот (= старый чанк)
    t4 = total % 4                          # число частей m обязано давать тот же остаток

    def _pieces(m: int) -> list[int] | None:
        if m < 2 or (total - m) % 4 != 0:
            return None
        a, rem = divmod((total - m) // 4, m)
        if a < 12:                          # часть короче 49 кадров
            return None
        p = [4 * (a + 1) + 1] * rem + [4 * a + 1] * (m - rem)
        return p if max(p) <= SHOT_MAX_FRAMES else None

    for m in range(max(2, math.ceil(total / SHOT_MAX_FRAMES)), total // MIN_SHOT_FRAMES + 1):
        p = _pieces(m)
        if p:
            return p
    # фолбэк: части в [49, MAX_CHUNK_FRAMES], минимальное число шотов
    for m in range(max(2, math.ceil(total / MAX_CHUNK_FRAMES)), total // MIN_SHOT_FRAMES + 1):
        if m % 4 == t4 and (total - m) % 4 == 0:
            a, rem = divmod((total - m) // 4, m)
            if 12 <= a <= 60:               # части в [49, 241]
                p = [4 * (a + 1) + 1] * rem + [4 * a + 1] * (m - rem)
                assert sum(p) == total, f"шоты {sum(p)} != чанки {total}"
                return p
    return chunks                           # страховка: прежний план чанков


def normalize_shot_frames(frames: int) -> int:
    """Ближайшая валидная длина шота: вид 4n+1, внутри [49, 241]."""
    f = max(MIN_SHOT_FRAMES, min(int(frames), MAX_CHUNK_FRAMES))
    return 4 * round((f - 1) / 4) + 1


def normalize_custom_shots(frames_list: list[int], dialogue_seconds: float,
                           fps: int = FPS_DEFAULT) -> tuple[list[int] | None, str]:
    """План шотов из монтажного редактора -> валидный план той же сцены.

    Контракт НЕ меняется: сумма кадров шотов обязана равняться сумме кадров
    plan_scene_chunks(dialogue_seconds) — иначе аудио-таймлайн разъедется со
    видео. Арифметика 4n+1: сумма m шотов даёт остаток m (mod 4), поэтому
    число шотов подгоняется под (сумма_чанков mod 4) добавлением/удалением
    одного-двух шотов, затем кадры перераспределяются с сохранением пропорций
    пользователя. Если свести невозможно (сцена короче m * 49 кадров) —
    (None, причина).
    """
    if not frames_list:
        return None, "пустой план шотов"
    try:
        chunks_total = sum(plan_scene_chunks(dialogue_seconds, fps))
    except (TypeError, ValueError):
        return None, "не удалось посчитать длину сцены"
    max_m = chunks_total // MIN_SHOT_FRAMES
    min_m = max(1, -(-chunks_total // MAX_CHUNK_FRAMES))    # ceil
    if max_m < 1:
        return None, f"сцена слишком короткая для шотов ({chunks_total} кадров)"
    m = len(frames_list)
    if m > max_m:
        m = max_m     # слишком много шотов — прижимаем к максимуму, затем разделим
    # число шотов должно давать тот же остаток mod 4, что и сумма кадров
    # число шотов должно давать тот же остаток mod 4, что и сумма кадров
    note = ""
    if (chunks_total - m) % 4 != 0:
        want = m
        for cand in range(min_m, max_m + 1):
            if (chunks_total - cand) % 4 == 0 and abs(cand - want) <= 3:
                m = cand
                note = (f"число шотов {want} -> {m}: сумма {chunks_total} кадров "
                        f"требует кратности (арифметика 4n+1)")
                break
        if not note:
            return None, (f"число шотов {m} не согласуется с суммой {chunks_total} "
                          f"кадрами (арифметика 4n+1); диапазон {min_m}-{max_m}")
    # базовые длины — пропорции пользователя, затем равномерная добивка к сумме
    base = [max(1, int(f)) for f in frames_list]
    if len(base) < m:                   # шотов стало больше — дублируем длинные
        for _ in range(m - len(base)):
            base.append(max(base))
    if len(base) > m:                   # шотов меньше — сливаем лишние в длинные
        keep = sorted(base, reverse=True)[:m]
        keep[0] += sum(sorted(base, reverse=True)[m:])
        base = keep
    total_base = sum(base) or 1
    # распределяем (chunks_total - m)/4 четвёрок кадров пропорционально базе
    quads = (chunks_total - m) // 4
    shots, acc = [], 0.0
    for b in base:
        acc += quads * b / total_base
        take = int(acc)
        shots.append(take)
        acc -= take
    shots[-1] = quads - sum(shots[:-1])      # хвост округлений — последнему
    out = [4 * n + 1 for n in shots]
    # дотяжка: сначала клампим каждый шот в [49, 241], затем сводим сумму
    for i in range(m):
        out[i] = max(MIN_SHOT_FRAMES, min(out[i], MAX_CHUNK_FRAMES))
    guard = 0
    while sum(out) != chunks_total:
        diff = chunks_total - sum(out)
        step = 4 if diff > 0 else -4
        idxs = sorted(range(m), key=lambda k: -out[k]) if diff > 0 else \
            sorted(range(m), key=lambda k: out[k])
        for i in idxs:
            nxt = out[i] + step
            if MIN_SHOT_FRAMES <= nxt <= MAX_CHUNK_FRAMES:
                out[i] = nxt
                break
        else:
            return None, f"сумму {sum(out)} не свести к {chunks_total} кадрам"
        guard += 1
        if guard > 100000:
            return None, "выравнивание суммы не сошлось"
    msg = note or f"сумма {sum(out)} кадров = чанкам сцены ({chunks_total})"
    return out, msg


def scene_video_seconds(dialogue_seconds: float, fps: int = FPS_DEFAULT) -> float:
    """Длительность сцены в видео (сек) = сумма чанков / fps. Ровно то, что отрендерит
    generate_video.py при тех же dialogue_seconds и fps."""
    return sum(plan_scene_chunks(dialogue_seconds, fps)) / fps


def episode_video_seconds(scene_dialogues, fps: int = FPS_DEFAULT) -> float:
    """Общая длительность эпизода (сек) = сумма длин всех сцен."""
    return sum(scene_video_seconds(d, fps) for d in scene_dialogues)


def episode_length_report(scene_dialogues: dict[int, float], fps: int = FPS_DEFAULT) -> str:
    """Человекочитаемый отчёт по длительностям (для предупреждений о превышении лимита серии)."""
    rows = []
    for n in sorted(scene_dialogues):
        sec = scene_video_seconds(scene_dialogues[n], fps)
        flag = "  <-- длинная сцена, разбейте в сценарии" if sec > SCENE_SOFT_MAX_SECONDS else ""
        rows.append(f"  сцена {n}: {scene_dialogues[n]:.1f} c реплик -> {sec:.1f} c видео{flag}")
    total = episode_video_seconds(scene_dialogues.values(), fps)
    status = "OK" if total <= EPISODE_MAX_SECONDS else f"ПРЕВЫШЕН ЛИМИТ {EPISODE_MAX_SECONDS} С"
    rows.append(f"  ИТОГО: ~{total:.1f} c ({status})")
    return "\n".join(rows)
