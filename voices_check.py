#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Проверка референсов голосов «на слух»: что Chatterbox берёт из записи и что получается.

Для каждого файла из папки voices/ :
  1) печатает паспорт записи (длительность, частота, каналы, громкость) и
     предупреждения — короткий/длинный/тихий референс;
  2) синтезирует ОДНУ И ТУ ЖЕ тестовую фразу в двух вариантах ручек:
       <имя>_strict.wav   (exag=0.35, cfg=0.45, temp=0.7 — максимально близко к тембру)
       <имя>_default.wav  (exag=0.5,  cfg=0.5,  temp=0.8 — как в пайплайне по умолчанию)
  3) плюс один общий файл _default_voice.wav — голос модели БЕЗ референса,
     чтобы было с чем сравнивать (если ваши файлы звучат как он — референс не применился).

Использование:
  python voices_check.py                       # папка voices/, результат в output/voice_check/
  python voices_check.py --voices-dir voices --out output/voice_check --text "своя фраза"

Слушайте и сравнивайте три звена: ваш референс -> клон -> дефолтный голос модели.
Если клон ≈ референс — параметры *_strict переносите в story_bible.json этого персонажа.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import generate_audio as ga  # resolve_reference / load_chatterbox / SAMPLE_RATE

# UTF-8-потоки: не зависеть от ANSI-кодировки консоли фермы (cp1251)
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


TEST_TEXT = ("Это проверка голоса. Я произношу одну и ту же фразу, "
             "чтобы вы могли сравнить тембр с вашим референсом на слух.")
AUDIO_EXT = (".wav", ".mp3", ".flac", ".ogg")

STRICT = {"exaggeration": 0.35, "cfg": 0.45, "temperature": 0.7}
DEFAULTS = {"exaggeration": 0.5, "cfg": 0.5, "temperature": 0.8}


def analyze(path: Path) -> list[str]:
    """Паспорт записи: длительность/частота/каналы/громкость + предупреждения."""
    import numpy as np
    import soundfile as sf
    notes = []
    try:
        info = sf.info(str(path))
    except Exception as e:
        return [f"НЕ ЧИТАЕТСЯ soundfile ({e}) — конвертируйте в wav и положите снова"]
    dur = info.frames / max(info.samplerate, 1)
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    rms = float(np.sqrt(np.mean(np.square(data[:, 0])))) if len(data) else 0.0
    db = 20 * np.log10(rms) if rms > 1e-6 else -120.0
    print(f"  {path.name}: {dur:.1f} c, {info.samplerate} Гц, "
          f"{info.channels} кан., громкость {db:.0f} дБFS")
    if dur < 3:
        notes.append("короче 3 c — клон получится слабым, возьмите запись 5-12 c")
    if dur > 20:
        notes.append("длиннее 20 c — модель обрежет, лучше заранее порезать до 5-12 c")
    if db < -30:
        notes.append("очень тихая запись — поднимите громкость, иначе тембр не зашьюется")
    if info.samplerate < 16000:
        notes.append("частота ниже 16 кГц — источник низкого качества, ищите запись лучше")
    if info.channels > 2:
        notes.append("больше 2 каналов — конвертируйте в mono/stereo")
    return notes


def synth_variant(ref: Path | None, params: dict, out_path: Path) -> bool:
    vcfg = {"engine": "chatterbox", "speaker": "kseniya",
            "reference_wav": str(ref) if ref else "",
            **params}
    return ga.synth_line_chatterbox(TEST_TEXT, vcfg, "", out_path)


def main():
    global TEST_TEXT
    p = argparse.ArgumentParser()
    p.add_argument("--voices-dir", default="voices")
    p.add_argument("--out", default="output/voice_check")
    p.add_argument("--text", default=TEST_TEXT, help="тестовая фраза для всех проб")
    args = p.parse_args()

    TEST_TEXT = args.text.strip() or TEST_TEXT

    vdir = Path(args.voices_dir)
    if not vdir.is_absolute():
        vdir = Path(__file__).parent / vdir
    refs = sorted(f for f in vdir.iterdir()
                  if f.suffix.lower() in AUDIO_EXT and f.is_file()) if vdir.is_dir() else []
    out_dir = Path(__file__).parent / args.out
    out_dir.mkdir(parents=True, exist_ok=True)

    if not refs:
        print(f"В папке {vdir} нет аудиофайлов {', '.join(AUDIO_EXT)} — проверять нечего.")
        print("Положите референсы (5-12 c чистой речи, один говорящий) и повторите.")
        return 1

    print("=== Паспорт референсов ===")
    problems = {}
    for f in refs:
        pr = analyze(f)
        problems[f.name] = pr
        for note in pr:
            print(f"    ВНИМАНИЕ: {note}")

    print("\n=== Пробные синтезы ===")
    import soundfile as sf
    # совместимость версий: voices_check.py и generate_audio.py идут парой из zip
    if not hasattr(ga, "check_chatterbox_env"):
        print("\nОШИБКА: ваш generate_audio.py устарел (нет check_chatterbox_env) — "
              "voices_check.py и generate_audio.py идут парой. Распакуйте "
              "series_pipeline_fixed.zip ЦЕЛИКОМ поверх папки и замените ВСЕ файлы "
              "(generate_audio.py, voices_check.py, timing_core.py), а не только один.")
        return 1
    problem = ga.check_chatterbox_env()
    if problem:
        print(f"\nChatterbox не загрузится: {problem}")
        return 1
    try:
        import torchaudio  # noqa: F401  (нужен для ресемпла внутри generate_audio)
        model = ga.load_chatterbox()
    except Exception as e:
        print(f"\nChatterbox не загрузился: {e}")
        return 1

    # 0) голос модели БЕЗ референса — эталон «референс не применился»
    try:
        wav = model.generate(text=TEST_TEXT, language_id="ru", audio_prompt_path=None,
                             exaggeration=DEFAULTS["exaggeration"],
                             cfg_weight=DEFAULTS["cfg"], temperature=DEFAULTS["temperature"])
        if model.sr != ga.SAMPLE_RATE:
            import torchaudio
            wav = torchaudio.functional.resample(wav, model.sr, ga.SAMPLE_RATE)
        sf.write(str(out_dir / "_default_voice.wav"),
                 wav.squeeze(0).cpu().numpy(), ga.SAMPLE_RATE)
        print("  _default_voice.wav — голос модели без референса (для сравнения)")
    except Exception as e:
        print(f"  дефолтный голос не синтезировался ({e}) — продолжаю по референсам")

    ok_any = False
    for f in refs:
        stem = f.stem
        for tag, params in (("strict", STRICT), ("default", DEFAULTS)):
            target = out_dir / f"{stem}_{tag}.wav"
            if synth_variant(f, params, target):
                ok_any = True
            else:
                print(f"    {stem}_{tag}.wav не получился — см. причину выше")

    if not ok_any:
        print("\nНи один клон не синтезировался — озвучка в пайплайне сейчас идёт на Silero. "
              "Разберите причины в логе выше (обычно: не установлен пакет / нет файла / OOM).")
        return 1

    # A/B/C проба ударений: встроенный авто-stresser chatterbox требует пакет
    # russian_text_stresser (github-only, spacy-пин — на новых Python не ставится),
    # поэтому в пайплайне ударения расставляет офлайн-словарь ru_stress.sqlite
    # (2.9 млн слов) + STRESS_MAP + inline-маркеры «звон+ит» / «зво'нит».
    try:
        print("\n=== Проба ударений ===")
        probe_plain = "Он позвонит вам вечером и подтвердит договор."
        probe_auto = ga.apply_stress(probe_plain)     # офлайн-словарь + STRESS_MAP
        probe_marks = ga.apply_stress("Он позвони+т вам ве+чером и подтверди+т догово+р.")
        for tag, txt in (("plain", probe_plain), ("auto", probe_auto), ("marks", probe_marks)):
            wav = model.generate(text=txt, language_id="ru",
                                 exaggeration=DEFAULTS["exaggeration"],
                                 cfg_weight=DEFAULTS["cfg"], temperature=DEFAULTS["temperature"])
            if model.sr != ga.SAMPLE_RATE:
                import torchaudio
                wav = torchaudio.functional.resample(wav, model.sr, ga.SAMPLE_RATE)
            sf.write(str(out_dir / f"_stress_{tag}.wav"),
                     wav.squeeze(0).cpu().numpy(), ga.SAMPLE_RATE)
            print(f"  _stress_{tag}.wav — «{txt}»")
        print("  Слушайте: auto — это те же авто-ударения, что пайплайн ставит сам")
        print("  (офлайн-словарь + STRESS_MAP); marks — ручные inline-маркеры,")
        print("  они перекрывают словарь, если слово всё ещё звучит неверно.")
    except Exception as e:
        print(f"  проба ударений не удалась ({e}) — не критично")

    print(f"\nГотово. Слушайте {out_dir} в таком порядке:")
    print("  1. ваш референс из voices/")
    print("  2. <имя>_strict.wav  — если тембр совпал с референсом, берите эти ручки")
    print("  3. <имя>_default.wav — как звучит пайплайн по умолчанию")
    print("  4. _default_voice.wav — если какие-то из ваших файлов звучат ТАК, референс не работал")
    print("  5. _stress_plain vs _stress_auto vs _stress_marks — ударения:")
    print("     без помет / офлайн-словарь (как в пайплайне) / ручные inline-маркеры")
    return 0


if __name__ == "__main__":
    sys.exit(main())
