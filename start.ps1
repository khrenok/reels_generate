#
 start.ps1 — оркестратор фермы: полный цикл для ВСЕХ эпизодов.
 Запуск:  powershell -ExecutionPolicy Bypass -File start.ps1
      или с генерацией новых серий:  .\start.ps1 -NewEpisodes 2
      перерендерить всё с нуля:      .\start.ps1 -Force
      разрешить серии длиннее 3 мин: .\start.ps1 -AllowLongEpisodes
      чище движение видео (30-40):   .\start.ps1 -Steps 30
      выбрать движок озвучки:       .\start.ps1 -TTSEngine chatterbox  (auto|silero|chatterbox, см. VOICES_GUIDE.md)
      мягкие субтитры вместо вжатых: .\start.ps1 -SoftSubs  (по умолчанию вжигаем: TikTok/Reels дорожку mov_text не показывают)

 Логика:
 1. (опционально) генерирует -NewEpisodes новых сценариев
 2. Выгружает модель Ollama из VRAM (иначе первый Flux-рендер может поймать OOM на 16 ГБ)
 3. Находит все episodes\ep*.json
 4. Для каждого, у которого ещё нет финального voiced-ролика:
    озвучка-замер -> КОНТРОЛЬ ДЛИТЕЛЬНОСТИ СЕРИИ (цель 2-3 мин, потолок 190 c) -> видео -> звук+субтитры
 Уже готовые эпизоды пропускаются — скрипт можно перезапускать сколько угодно.

 Требования к папкам:
   $AI    — generate_episode.py, story_bible_template.json, season_plan.json
   $VIDEO — generate_video.py, generate_audio.py, timing_core.py, workflow_api.json,
            image_workflow_api.json, ru_stress_offline.py, ru_stress.sqlite
            (словарь ударений 2.9 млн слов — авто-ударения Chatterbox без spacy;
             без него пайплайн работает на STRESS_MAP, скрипт предупредит)
#>

param(
    [int]$NewEpisodes = 0,        # сколько новых сценариев сгенерировать перед рендером
    [string]$Model = "t-tech/T-pro-it-2.1:q4_K_M",   # ЕДИНАЯ модель с generate_episode.py
    [string]$AI    = "D:\Project X\AI4",             # папка сценариев
    [string]$VIDEO = "D:\Project X\AI4",             # папка видео
    [int]$MaxEpisodeSeconds = 190,                   # жёсткий потолок серии (3 мин + запас на стыки)
    [switch]$Force,                                  # игнорировать кэш кадров/клипов/озвучки
    [switch]$AllowLongEpisodes,                      # не пропускать серии, выбившиеся из лимита
    [string]$TTSEngine = "auto",                      # движок озвучки
    [switch]$SoftSubs,                                # НЕ вжигать субтитры (дорожка mov_text); по умолчанию — вжигаем: платформы рилсов мягкие субтитры не показывают
    [int]$Steps = 0                                  # steps видео-сэмплера: 0 = как в workflow; 30-40 — чище руки/лица (рендер дольше)
)

$Bible = "$AI\story_bible.json"
$ErrorActionPreference = "Stop"
$forceArgs = @()
if ($Force) { $forceArgs = @("--force") }
$stepsArgs = @()
if ($Steps -gt 0) { $stepsArgs = @("--steps", "$Steps") }
$burnArgs = @("--burn")
if ($SoftSubs) { $burnArgs = @() }   # рилсы смотрят без звука и без мягких субтитров — по умолчанию вжигаем

# --- Preflight: словарь ударений для Chatterbox (авто-ударения без spacy) ---
# ru_stress.sqlite + ru_stress_offline.py лежат рядом с generate_audio.py.
# Без словаря озвучка продолжит работать на STRESS_MAP, но авто-ударения
# для редких слов пропадут — предупреждаем один раз, не блокируем.
if (-not (Test-Path "$VIDEO\ru_stress.sqlite") -or -not (Test-Path "$VIDEO\ru_stress_offline.py")) {
    Write-Warning "Не найден ru_stress.sqlite/ru_stress_offline.py в $VIDEO — авто-ударения Chatterbox отключены (работает только STRESS_MAP). Словарь не входит в git (104 МБ > лимита 100 МБ) — скопируйте его из series_pipeline_fixed.zip рядом с generate_audio.py."
}

function Step($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }

# --- Шаг 1: новые сценарии (если просили) ---
if ($NewEpisodes -gt 0) {
    Step "Генерация $NewEpisodes новых сценариев"
    Set-Location $AI
    python generate_episode.py --episodes $NewEpisodes --model $Model
    if ($LASTEXITCODE -ne 0) { throw "generate_episode завершился с ошибкой" }

    # --- Шаг 1.5: выгружаем модель Ollama из VRAM ---
    # По умолчанию Ollama держит модель ~5 минут после запроса (keep_alive),
    # и Flux/ComfyUI на 16-гигабайтной карте может поймать OOM на первом кадре.
    try {
        $body = @{ model = $Model; keep_alive = 0 } | ConvertTo-Json
        Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/generate" -Method Post `
            -Body $body -ContentType "application/json" -TimeoutSec 15 | Out-Null
        Write-Host "Ollama выгружена из VRAM (keep_alive=0)" -ForegroundColor DarkGray
    } catch {
        Write-Host "(Ollama не отвечает — пропускаю выгрузку VRAM)" -ForegroundColor DarkGray
    }
}

# --- Шаг 2: находим все сценарии эпизодов ---
$episodes = Get-ChildItem "$AI\episodes\ep*.json" | Sort-Object Name
if (-not $episodes) { Write-Host "Нет сценариев в $AI\episodes\"; exit 0 }

# --- Шаг 3: полный цикл по каждому эпизоду ---
foreach ($epFile in $episodes) {
    $num    = [int]($epFile.BaseName -replace '\D', '')     # ep003.json -> 3
    $epJson = $epFile.FullName
    $epOut  = "$VIDEO\output\ep{0:d3}" -f $num              # отдельная папка на эпизод
    $final  = "$epOut\episode_{0:d3}_final.mp4" -f $num
    $voiced = "$epOut\episode_{0:d3}_voiced.mp4" -f $num

    if (Test-Path $voiced) {
        Write-Host "Эпизод $num уже готов ($voiced), пропускаю"
        continue
    }

    Step "Эпизод $num — озвучка (замер таймингов)"
    Set-Location $VIDEO
    python generate_audio.py --episode $epJson --bible $Bible --out $epOut --timing-only --engine $TTSEngine @forceArgs
    if ($LASTEXITCODE -ne 0) { Write-Host "Ошибка озвучки эпизода $num, пропускаю"; continue }

    # --- контроль лимита длительности серии (цель: 2-3 минуты, потолок 190 c) ---
    $timingPath = "$epOut\timing.json"
    if ((Test-Path $timingPath) -and (-not $AllowLongEpisodes)) {
        $timing = Get-Content $timingPath -Raw | ConvertFrom-Json
        $totalSec = [double]$timing.total_seconds
        if ($totalSec -gt $MaxEpisodeSeconds) {
            $msg = "Эпизод {0}: озвучка ~{1} c превышает лимит {2} c. Сократите диалоги в сценарии (самые длинные сцены видны в timing.json) или запустите с -AllowLongEpisodes. Эпизод пропущен." -f $num, [math]::Round($totalSec, 1), $MaxEpisodeSeconds
            Write-Warning $msg
            continue
        }
    }

    if (-not (Test-Path $final)) {
        Step "Эпизод $num — генерация видео"
        python generate_video.py --episode $epJson --workflow "$VIDEO\workflow_api.json" `
            --image-workflow "$VIDEO\image_workflow_api.json" --bible $Bible `
            --timing "$epOut\timing.json" --out $epOut @forceArgs @stepsArgs
        if ($LASTEXITCODE -ne 0) { Write-Host "Ошибка рендера эпизода $num, пропускаю"; continue }
    }

    Step "Эпизод $num — звук и субтитры"
    python generate_audio.py --episode $epJson --video $final --bible $Bible --out $epOut --engine $TTSEngine @burnArgs @forceArgs
    if ($LASTEXITCODE -ne 0) { Write-Host "Ошибка наложения звука эпизода $num, пропускаю"; continue }

    Write-Host "Эпизод $num ГОТОВ: $voiced" -ForegroundColor Green
}

Step "Ферма завершила работу"
Get-ChildItem "$VIDEO\output\*\*_voiced.mp4" | ForEach-Object { Write-Host $_.FullName }
