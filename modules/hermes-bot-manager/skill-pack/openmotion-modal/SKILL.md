---
name: openmotion-modal
description: Создание моушн-видео, Reels/Shorts, анимированных графиков, карточек с цифрами, титров и AI B-roll через OpenMotion (HyperFrames HTML5 + GSAP 3.12) с быстрым облачным рендером на Modal.com (video_editor_modal_render) и генерацией видеофонов Wan 3.0 (video_editor_broll). Читай перед созданием любого ролика с нуля, инфографики, промо или гибридного рилса.
metadata:
  hermes:
    tags: [openmotion, hyperframes, modal, video, reels, motion-graphics, broll, wan3, gsap]
---

# OpenMotion + Modal.com Cloud Video & Wan 3.0 B-Roll

> **Активация ленивых инструментов плагинов:** если нужный инструмент (`video_editor_*`, `passive_secretary_*`, `fin_*`, `zoom_*`, `fathom_*`, `channel_*`) ещё не подгружен в схему текущего хода, активируй его сразу одним вызовом `tool_describe(tools=[...])` без пробного вызова вслепую.

Используй этот навык, когда пользователь просит создать ролик с нуля, моушн-графику, анимированный график/метрики, инвест-карточку, анонс, кинетическую типографику или AI B-roll (без исходного «говорящего лица» либо как графическую вставку).

> Если пользователь прислал готовые видеоисходники с речью (Stories, кружки, говорящая голова) для нарезки — прочитай также `skill_view("video-editor")`.

---

## 1. Выбор режима работы (3 пути)

1. **Быстрый декларативный рендер (`video_editor_modal_render` с `scenes[]` или `title`/`bullets`):**
   - Подходит для быстрых промо-рилсов, тезисных карточек, плашек поверх AI B-roll и озвучки (1 вызов, рендер 20–45 сек в облаке Modal.com, `30 fps`, `-14 LUFS`).
   - Передавай `scenes=[{kicker, title, subtitle, bullets, lower_third, duration, broll_path, theme}]`, `captions=[{text, start, end}]`, `audio_path`, `ratio="9:16"`.
2. **Кастомный код OpenMotion / HyperFrames (`project_dir` в `~/workspace/openmotion/<slug>`):**
   - Подходит, когда нужна **настоящая режиссёрская анимация из кода**: растущие графики и линии, бегущие счётчики (`0 -> 140 млн ₽`), сравнение «Было / Стало», таблицы, SVG-стрелки, многослойные сцены, нестандартная вёрстка под бренд клиента.
   - Пишешь HTML5 + CSS + GSAP 3.12 в `~/workspace/openmotion/<slug>/index.html` (и при необходимости `compositions/*.html`), затем рендеришь в облаке Modal.com вызовом:
     `video_editor_modal_render(project_dir="/home/<профиль>/workspace/openmotion/<slug>", output_filename="<slug>.mp4")`
   - Подробные готовые шаблоны графиков и карточек: `skill_view("openmotion-modal", file_path="references/openmotion-patterns.md")`.
3. **Делегирование сложного многосценового ролика субагенту (`delegate_task`):**
   - Если ролик длиннее 20–30 секунд или состоит из 4+ кастомных сцен с озвучкой и B-roll, можешь поручить сборку `project_dir` субагенту через `delegate_task`, явно указав в задаче: *«Сначала вызови `skill_view("openmotion-modal")` и `skill_view("openmotion-modal", file_path="references/openmotion-patterns.md")`, собери проект в `~/workspace/openmotion/<slug>`, отрендери через `video_editor_modal_render`, проверь ключевые кадры через `vision_analyze` и верни путь к готовому MP4»*.

---

## 2. AI B-Roll через Wan 3.0 (`video_editor_broll`)

Когда ролику нужен живой кинематографичный видеофон (архитектура, офис, стройка, спорт, город, предметная съёмка):
- Вызови `video_editor_broll(prompt=..., seconds=5, resolution="720p", ratio="9:16", reference_image_path=...)`.
- Промпт пиши конкретно: объект, движение камеры (`smooth dolly-in`, `aerial pan`), свет, атмосфера, без текста в кадре (`no text, no watermark`).
- Для оживления реального фото клиента или объекта передай локальный путь `reference_image_path` внутри домашней папки профиля.
- Полученный `output_path` (`~/workspace/broll/<name>.mp4`) можно:
  - передать напрямую как `broll_path` в декларативный `video_editor_modal_render`, ИЛИ
  - скопировать в `~/workspace/openmotion/<slug>/assets/bg.mp4` и подключить тегом `<video>` внутри кастомного проекта OpenMotion.

---

## 3. Озвучка для OpenMotion-ролика (без фоновой музыки по умолчанию)

Если нужен закадровый голос:
1. Сгенерируй речь через `text_to_speech` (или `video_editor_voice`). Все английские бренды, аббревиатуры и цифры в тексте для озвучки пиши **100% русской фонетикой** (`БЛОКС`, `ИМПУЛЬС`, `ГАБ`, `Клод Опус`, `сто сорок миллионов рублей`), а в титрах на экране оставляй красивое оригинальное написание (`BLOKS`, `140 млн ₽`).
2. **Музыку (BGM) по умолчанию НЕ накладывай** — ролик сдаётся с чистым голосом `-14 LUFS` (музыку добавляй только по прямой просьбе пользователя).
3. Узнай точную длительность аудио через `execute_code` (`ffprobe` / PyAV) и выставь `data-duration` корневой композиции равным длительности аудио (+0.25 с хвоста).

---

## 4. Технический контракт OpenMotion / HyperFrames (`project_dir`)

Брокер Modal.com (`cloud_video_broker`) автоматически подкладывает в `stage_proj/assets/`:
- локальный `assets/gsap.min.js` (GSAP 3.12 — работает без интернета в облачном контейнере!),
- кириллические шрифты `Onest` (`400`, `700`, `900`), `Unbounded` (`900`) и `JetBrains Mono` (`400`, `700`) с полной поддержкой `Ё`, `ё`, `₽`, `№`,
- `hyperframes.json` и тихий аудиопоток `_hf_silence.wav`, если ролик без звука.

### Жёсткие правила вёрстки и анимации:
1. **Корневой `index.html`** обязан содержать элемент с `data-composition-id="main"`, `data-width`, `data-height`, `data-fps="30"` и `data-duration="<секунды>"` (первый атрибут `data-duration` в `index.html` определяет длину всего MP4!).
2. **Детерминированный таймлайн:** каждая композиция создаёт `const tl = gsap.timeline({ paused: true });` и регистрирует его в `window.__timelines = window.__timelines || {}; window.__timelines["main"] = tl;` (для подкомпозиций — по их `data-composition-id`).
3. **Запрещено:** `Date.now()`, `Math.random()` без фиксированного seed, `setInterval`/`setTimeout`, `repeat: -1`, внешние `https://` скрипты/шрифты/картинки (в облачном рендере внешние CDN замедляют или ломают кадры — используй только локальные `assets/...` и встроенный SVG).
4. **Никакого конфликта CSS и GSAP:** не задавай CSS `transform` на элементах, которые двигаешь через GSAP (`x`, `y`, `scale`, `rotation`). Анимируй трансформы и `opacity`, а не `top`/`left`/`width`/`height`.
5. **Безопасные зоны Reels (`1080x1920`):**
   - Весь значимый контент и карточки держи в `x: 84..996 px`, `y: 210..1610 px` (сверху интерфейс Reels/Stories, снизу описание и кнопки).
   - Если внизу идут субтитры (`bottom: 340px`), плашку спикера (`lower-third`) поднимай минимум на `bottom: 490px`, чтобы слои никогда не перекрывались.
6. **Аудио и видео внутри `index.html`:**
   - Видеофон: `<video id="bg-vid" class="clip" src="assets/bg.mp4" muted playsinline preload="auto" data-start="0" data-duration="8.0" data-track-index="0" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;"></video>`
   - Озвучка: `<audio id="vo-main" class="clip" src="assets/voice.mp3" data-start="0" data-duration="8.0" data-track-index="2"></audio>` (у каждого `<audio>` обязательно есть `id`!).

### Минимальный рабочий каркас однофайлового проекта (`~/workspace/openmotion/<slug>/index.html`)

```html
<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body { width: 1080px; height: 1920px; overflow: hidden; background: #0E0F14; }
    #main {
      position: relative; width: 1080px; height: 1920px; overflow: hidden;
      font-family: Onest, sans-serif; color: #F4F2EC;
      background: radial-gradient(780px 560px at 50% 32%, rgba(110,86,248,0.24) 0%, rgba(14,15,20,0) 72%), #0E0F14;
    }
    .safe {
      position: absolute; left: 84px; right: 84px; top: 220px; bottom: 320px;
      display: flex; flex-direction: column; justify-content: center; gap: 28px;
    }
    .kicker {
      align-self: flex-start; font-family: JetBrains Mono, monospace; font-weight: 700;
      font-size: 22px; letter-spacing: 0.05em; text-transform: uppercase;
      color: #5CE0B2; background: rgba(47,191,143,0.15); border: 1px solid rgba(47,191,143,0.45);
      border-radius: 999px; padding: 10px 24px; opacity: 0;
    }
    .headline {
      font-family: Unbounded, Onest, sans-serif; font-weight: 900;
      font-size: 64px; line-height: 1.08; letter-spacing: -0.02em; opacity: 0;
    }
    .metric-card {
      background: rgba(21,24,34,0.88); border: 1.5px solid rgba(255,255,255,0.16);
      border-radius: 28px; padding: 40px 44px; opacity: 0;
    }
    .metric-val {
      font-family: Unbounded, sans-serif; font-weight: 900; font-size: 86px; color: #5CE0B2;
    }
    .metric-sub { font-size: 30px; font-weight: 700; color: #D2CEC4; margin-top: 10px; }
  </style>
  <script src="assets/gsap.min.js"></script>
</head>
<body>
  <div id="main" data-composition-id="main" data-width="1080" data-height="1920" data-fps="30" data-duration="6.0">
    <div class="safe">
      <div class="kicker" id="kicker">АНАЛИТИКА · 2026</div>
      <h1 class="headline" id="title">Рост выручки сети за квартал</h1>
      <div class="metric-card" id="card">
        <div class="metric-val" id="counter">+0%</div>
        <div class="metric-sub">Чистый операционный поток</div>
      </div>
    </div>
  </div>
  <script>
    (() => {
      const tl = gsap.timeline({ paused: true });
      const state = { val: 0 };
      const counterEl = document.getElementById("counter");

      tl.fromTo("#kicker", { opacity: 0, y: 16 }, { opacity: 1, y: 0, duration: 0.30, ease: "power3.out" }, 0.08);
      tl.fromTo("#title", { opacity: 0, y: 24 }, { opacity: 1, y: 0, duration: 0.38, ease: "power4.out" }, 0.18);
      tl.fromTo("#card", { opacity: 0, y: 30, scale: 0.96 }, { opacity: 1, y: 0, scale: 1, duration: 0.40, ease: "power3.out" }, 0.34);
      tl.to(state, {
        val: 142, duration: 1.8, ease: "power2.out",
        onUpdate: () => { counterEl.textContent = "+" + Math.round(state.val) + "%"; }
      }, 0.45);
      tl.to({}, { duration: 0.02 }, 5.98);

      window.__timelines = window.__timelines || {};
      window.__timelines["main"] = tl;
    })();
  </script>
</body>
</html>
```

---

## 5. Обязательная проверка кадра перед отправкой клиенту

Никогда не сдавай MP4 вслепую и **никогда не передавай сам `.mp4` в `vision_analyze`** (он принимает только изображения `.png`/`.jpg`):
1. `video_editor_modal_render` автоматически сохраняет 3 готовых PNG-кадра (`start.png`, `mid.png`, `end.png`) и возвращает их пути в массиве **`qa_frames`** ответа инструмента!
2. Передай `qa_frames[1]` (середина ролика) и при необходимости `qa_frames[2]` (финальные цифры) напрямую в `vision_analyze` (без вызова `execute_code` и `ffmpeg`): убедись, что кириллица (`Ё`, `₽`, `%`) отрендерилась чётко, нет пустого чёрного экрана, обрезанных краёв или наложения плашек на субтитры.
3. Если заметил дефект вёрстки — исправь `index.html`, перерендери через `video_editor_modal_render` и перепроверь новый `qa_frames[1]`.
4. Отправь готовый файл пользователю отдельной строкой:
   `MEDIA:/home/<профиль>/workspace/renders/<имя>.mp4`
