# Проверенные паттерны OpenMotion / HyperFrames (1080x1920, 30fps)

## Паттерн 1. Анимированный SVG-график роста + бегущая цифра (Reels Chart)

Используй для демонстрации роста выручки, заполняемости объектов, капитализации ГАБ, конверсии или KPI:
- Рисуй сетку и линию в `<svg viewBox="0 0 840 420" width="840" height="420">`.
- Для плавной прорисовки кривой задай `stroke-dasharray="1400"` и `stroke-dashoffset="1400"`, затем анимируй `tl.to("#chart-line", { strokeDashoffset: 0, duration: 1.9, ease: "power2.inOut" }, 0.5)`.
- Одновременно анимируй числовой объект `const m = { v: 0 }; tl.to(m, { v: target, duration: 1.9, ease: "power2.out", onUpdate() { el.textContent = ... } }, 0.5);` и светящуюся точку финала `#chart-dot` (`scale: 0 -> 1`).

## Паттерн 2. Многосценовый ролик через `compositions/sc0.html`, `sc1.html`, ...

Когда в ролике 2–6 разных смысловых экранов (например: 1) Хук, 2) Цифры сделки, 3) Вывод / CTA):
- В `index.html` размести сцены с точными `data-start` и `data-duration`:
  ```html
  <div id="main" data-composition-id="main" data-width="1080" data-height="1920" data-fps="30" data-duration="12.0">
    <div id="s0" class="clip" data-start="0.0" data-duration="4.0" data-track-index="1" data-composition-id="sc0" data-src="compositions/sc0.html"></div>
    <div id="s1" class="clip" data-start="4.0" data-duration="4.0" data-track-index="1" data-composition-id="sc1" data-src="compositions/sc1.html"></div>
    <div id="s2" class="clip" data-start="8.0" data-duration="4.0" data-track-index="1" data-composition-id="sc2" data-src="compositions/sc2.html"></div>
    <script>
      window.__timelines = window.__timelines || {};
      window.__timelines["main"] = gsap.timeline({ paused: true });
    </script>
  </div>
  ```
- Каждый файл `compositions/sc0.html` оборачивай строго в `<template> ... </template>`, корневому блоку внутри шаблона ставь `id="root" data-composition-id="sc0" data-width="1080" data-height="1920"` и регистрируй `window.__timelines["sc0"] = tl;`.

## Паттерн 3. Гибрид AI B-Roll (`video_editor_broll`) + Стеклянная инвест-карточка + Титры

1. Сгенерируй 5–8 с фонового видео через `video_editor_broll(prompt=..., ratio="9:16")`.
2. Скопируй MP4 в `~/workspace/openmotion/<slug>/assets/bg.mp4`.
3. В `index.html` положи `<video id="bg" class="clip" src="assets/bg.mp4" muted playsinline preload="auto" data-start="0" data-duration="6.0" data-track-index="0" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;"></video>`, поверх — затемняющий градиент `linear-gradient(180deg, rgba(10,12,18,0.68) 0%, rgba(10,12,18,0.22) 55%, rgba(10,12,18,0.82) 100%)`, в зоне `top: 230px` — карточку с цифрами, а в `bottom: 340px` — синхронные фразы субтитров.
