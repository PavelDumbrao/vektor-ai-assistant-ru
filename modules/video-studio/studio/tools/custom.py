"""custom: render and composite agent-authored Remotion TSX overlays in safe zones."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from claude_agent_sdk import tool

from .. import config, state
from ..plan import free_zones
from .common import json_result, rel, run, text_result, video_info
from .remotion import composite, face_overlap, load_runtime
from .watch import words_for

# Safe zone and vertical zone bands (Reels 1080x1920)
SAFE_X = (84, 996)
SAFE_Y = (210, 1610)
ZONE_BANDS = {
    "top": (210, 620),
    "middle": (620, 1150),
    "bottom_safe": (1500, 1610),
}
TOLERANCE = 24
CANVAS_WIDTH = 1080
CANVAS_HEIGHT = 1920

TSCONFIG_SRC = Path("/opt/video-skills/montage-templates/remotion/tsconfig.json")
NODE_MODULES_SRC = Path("/opt/remotion-runtime/node_modules")

SCHEMA = {
    "type": "object",
    "required": ["name", "tsx", "startMs", "durationMs", "zone"],
    "properties": {
        "name": {
            "type": "string",
            "pattern": r"^[a-z][a-z0-9_-]{1,23}$",
            "description": "Имя слоя (2-24 символа, латиница в нижнем регистре, цифры, дефис, подчеркивание).",
        },
        "tsx": {
            "type": "string",
            "description": "Исходник одного React-компонента по умолчанию экспортирующего композицию.",
        },
        "startMs": {
            "type": "integer",
            "description": "Время начала вставки в миллисекундах от начала ролика.",
        },
        "durationMs": {
            "type": "integer",
            "description": "Длительность показа слоя в миллисекундах.",
        },
        "zone": {
            "type": "string",
            "enum": ["top", "middle", "bottom_safe"],
            "description": "Зона размещения: top (210–620), middle (620–1150), bottom_safe (1500–1610).",
        },
        "props": {
            "type": "object",
            "description": "Параметры, передаваемые компоненту (defaultProps).",
        },
    },
}


def _latest() -> tuple[str, dict] | None:
    st = state.load()
    name = st.get("latest")
    art = (st.get("artifacts") or {}).get(name or "")
    return (name, art) if art else None


def build_custom_project(
    project_dir: Path,
    tsx: str,
    duration_ms: int,
    props: dict | None = None,
) -> Path:
    """Creates a standalone Remotion project on the fly for rendering custom TSX."""
    project_dir = Path(project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)

    # 1. package.json
    (project_dir / "package.json").write_text(json.dumps({"private": True}, indent=2), encoding="utf-8")

    # 2. tsconfig.json
    tsconfig_dst = project_dir / "tsconfig.json"
    if TSCONFIG_SRC.is_file():
        shutil.copy(TSCONFIG_SRC, tsconfig_dst)
    else:
        default_tsconfig = {
            "compilerOptions": {
                "target": "ES2018",
                "module": "Preserve",
                "moduleResolution": "Bundler",
                "jsx": "react-jsx",
                "strict": True,
                "noEmit": True,
                "lib": ["es2015"],
                "esModuleInterop": True,
                "skipLibCheck": True,
                "forceConsistentCasingInFileNames": True,
            },
            "exclude": ["remotion.config.ts"],
        }
        tsconfig_dst.write_text(json.dumps(default_tsconfig, indent=2), encoding="utf-8")

    # 3. node_modules symlink
    node_modules = project_dir / "node_modules"
    if node_modules.is_symlink() or node_modules.exists():
        if node_modules.is_dir() and not node_modules.is_symlink():
            shutil.rmtree(node_modules)
        else:
            node_modules.unlink()
    node_modules.symlink_to(NODE_MODULES_SRC)

    # 4. remotion.config.ts
    remotion_config = 'import { Config } from "@remotion/cli/config";\n\nConfig.setVideoImageFormat("png");\n'
    (project_dir / "remotion.config.ts").write_text(remotion_config, encoding="utf-8")

    # 5. src/Custom.tsx
    src_dir = project_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "Custom.tsx").write_text(tsx, encoding="utf-8")

    # 6. src/index.ts
    frames = max(1, int(round(duration_ms * 30 / 1000)))
    props_json = json.dumps(props or {}, ensure_ascii=False)
    index_ts = (
        'import {registerRoot, Composition} from "remotion"; import React from "react"; import Custom from "./Custom";\n'
        f'const Root = () => React.createElement(Composition, {{id: "Custom", component: Custom, durationInFrames: {frames}, fps: 30, width: {CANVAS_WIDTH}, height: {CANVAS_HEIGHT}, defaultProps: {props_json}}});\n'
        "registerRoot(Root);\n"
    )
    (src_dir / "index.ts").write_text(index_ts, encoding="utf-8")

    return project_dir


def render_custom_project(
    project_dir: Path,
    out_mov: Path,
    runtime: dict | None = None,
) -> subprocess.CompletedProcess:
    """Renders Remotion custom TSX composition to transparent ProRes 4444 .mov."""
    if runtime is None:
        runtime = load_runtime()

    out_mov = Path(out_mov)
    out_mov.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "nice", "-n", "10",
        "node",
        str(runtime["remotion"]),
        "render",
        "src/index.ts",
        "Custom",
        str(out_mov),
        "--codec=prores",
        "--prores-profile=4444",
        "--pixel-format=yuva444p10le",
        f"--browser-executable={runtime['chrome']}",
        "--concurrency=2",
        "--bundle-cache=false",
        "--overwrite",
    ]
    return subprocess.run(
        cmd,
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        timeout=900,
        stdin=subprocess.DEVNULL,
    )


def get_alpha_bbox_for_frame(frame_bytes: bytes, width: int = CANVAS_WIDTH, height: int = CANVAS_HEIGHT) -> list[int] | None:
    """Finds bounding box [min_x, min_y, max_x, max_y] of pixels with alpha > 16 in a raw grayscale frame."""
    min_y = -1
    for y in range(height):
        row = frame_bytes[y * width : (y + 1) * width]
        if max(row) > 16:
            min_y = y
            break
    if min_y == -1:
        return None

    max_y = min_y
    for y in range(height - 1, min_y - 1, -1):
        row = frame_bytes[y * width : (y + 1) * width]
        if max(row) > 16:
            max_y = y
            break

    min_x = width
    max_x = -1
    for y in range(min_y, max_y + 1):
        row = frame_bytes[y * width : (y + 1) * width]
        if max(row) <= 16:
            continue
        for x in range(min_x):
            if row[x] > 16:
                min_x = x
                break
        for x in range(width - 1, max(max_x, -1), -1):
            if row[x] > 16:
                max_x = x
                break

    return [min_x, min_y, max_x, max_y]


def check_layer_pixels(
    mov_path: Path,
    zone: str,
    duration_sec: float | None = None,
) -> tuple[list[list[int] | None], list[int]]:
    """Checks 5 uniform frames of .mov layer for alpha bbox within safe zone and designated zone band.

    Returns (frame_bboxes, overall_bbox) or raises ValueError on empty layer or zone violation.
    """
    mov_path = Path(mov_path)
    if duration_sec is None or duration_sec <= 0:
        try:
            info = video_info(mov_path)
            duration_sec = float(info.get("duration") or 1.0)
        except Exception:
            duration_sec = 1.0

    fps_val = 5.0 / max(0.1, duration_sec)
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(mov_path),
        "-vf", f"fps={fps_val:.4f},alphaextract,format=gray",
        "-vframes", "5",
        "-f", "rawvideo", "-pix_fmt", "gray", "-"
    ]
    proc = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg alpha extract failed: {proc.stderr.decode(errors='replace')[-300:]}")

    raw = proc.stdout
    frame_size = CANVAS_WIDTH * CANVAS_HEIGHT
    n_frames = len(raw) // frame_size

    frame_bboxes: list[list[int] | None] = []
    for i in range(min(5, n_frames)):
        fb = raw[i * frame_size : (i + 1) * frame_size]
        b = get_alpha_bbox_for_frame(fb, CANVAS_WIDTH, CANVAS_HEIGHT)
        frame_bboxes.append(b)

    non_empty = [b for b in frame_bboxes if b is not None]
    if not non_empty:
        raise ValueError("слой пустой: нет видимых пикселей с альфой > 16")

    overall = [
        min(b[0] for b in non_empty),
        min(b[1] for b in non_empty),
        max(b[2] for b in non_empty),
        max(b[3] for b in non_empty),
    ]

    if zone not in ZONE_BANDS:
        raise ValueError(f"Неизвестная зона '{zone}': допустимы top, middle, bottom_safe")

    z_bounds = ZONE_BANDS[zone]
    x_min, y_min, x_max, y_max = overall

    if (
        x_min < SAFE_X[0] - TOLERANCE
        or x_max > SAFE_X[1] + TOLERANCE
        or y_min < z_bounds[0] - TOLERANCE
        or y_max > z_bounds[1] + TOLERANCE
    ):
        raise ValueError(
            f"слой вне зоны: фактический bbox x={x_min}–{x_max}, y={y_min}–{y_max} выходит за границы зоны \"{zone}\" "
            f"(x {SAFE_X[0]}–{SAFE_X[1]}, y {z_bounds[0]}–{z_bounds[1]}). "
            f"уменьши/сдвинь элемент внутри композиции: холст {CANVAS_WIDTH}×{CANVAS_HEIGHT}, "
            f"рисуй в области x {SAFE_X[0]}–{SAFE_X[1]}, y {z_bounds[0]}–{z_bounds[1]}"
        )

    return frame_bboxes, overall


def _get_face_zones(job: Path, src: Path, latest_name: str, art: dict) -> list[dict]:
    """Retrieves face_zones from analysis cache or runs video-vision analyze."""
    cached_candidates = [
        job / "work" / "watch" / art.get("sha", "") / "vision" / "analysis.json",
        src.parent / "vision" / "analysis.json",
        job / "work" / "probe" / "vision" / "analysis.json",
    ]
    for cand in cached_candidates:
        if cand.is_file():
            try:
                cdata = json.loads(cand.read_text(encoding="utf-8"))
                if "face_zones" in cdata:
                    return cdata["face_zones"]
            except (OSError, ValueError):
                pass

    vision_dir = job / "work" / latest_name / "vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    run([
        config.VIDEO_VISION,
        "analyze",
        str(src),
        "--out", str(vision_dir),
        "--canvas", "1080x1920",
    ], timeout=600, nice=True)
    try:
        an = json.loads((vision_dir / "analysis.json").read_text(encoding="utf-8"))
        return an.get("face_zones") or []
    except (OSError, ValueError):
        return []


@tool(
    "custom_overlay",
    "Своя анимация агента как прозрачный слой в свободной зоне (top, middle, bottom_safe). "
    "Рендерит TSX в ProRes 4444, проверяет границы зоны по альфа-каналу, проверяет отсутствие перекрытия лица.",
    SCHEMA,
)
async def custom_overlay(args: dict) -> dict:
    # 1. Проверка последней версии из state
    latest = _latest()
    if not latest:
        return text_result("нет версии: сначала cut", True)
    latest_name, art = latest
    src = Path(art["path"])
    if not src.is_file() or state.sha(src) != art.get("sha"):
        return text_result("файл последней версии изменён вне студии: собери его заново инструментом cut", True)

    # Валидация входных аргументов
    name = args.get("name")
    if not name or not isinstance(name, str) or not re.match(r"^[a-z][a-z0-9_-]{1,23}$", name):
        return text_result("некорректное имя слоя 'name': должно соответствовать ^[a-z][a-z0-9_-]{1,23}$", True)

    tsx = args.get("tsx")
    if not tsx or not isinstance(tsx, str):
        return text_result("поле 'tsx' должно быть непустой строкой", True)

    start_ms = args.get("startMs")
    if start_ms is None or not isinstance(start_ms, int) or start_ms < 0:
        return text_result("поле 'startMs' должно быть неотрицательным целым числом", True)

    duration_ms = args.get("durationMs")
    if duration_ms is None or not isinstance(duration_ms, int) or duration_ms <= 0:
        return text_result("поле 'durationMs' должно быть положительным целым числом", True)

    zone = args.get("zone")
    if zone not in ZONE_BANDS:
        return text_result("поле 'zone' должно быть одним из: top, middle, bottom_safe", True)

    props = args.get("props") or {}
    if not isinstance(props, dict):
        return text_result("поле 'props' должно быть объектом", True)

    job = config.job_dir()

    # 2. Сборка проекта на лету
    project_dir = job / "work" / "custom" / name
    try:
        build_custom_project(project_dir, tsx, duration_ms, props)
    except Exception as exc:
        return text_result(f"Ошибка подготовки проекта Remotion: {exc}", True)

    # 3. Рендер в ProRes 4444 .mov
    out_mov = project_dir / f"{name}.mov"
    try:
        runtime = load_runtime()
    except Exception as exc:
        return text_result(f"Рантайм Remotion недоступен: {exc}", True)

    proc = render_custom_project(project_dir, out_mov, runtime=runtime)
    if proc.returncode != 0 or not out_mov.is_file():
        err_output = proc.stderr if proc.stderr else proc.stdout
        lines = (err_output or "").strip().splitlines()
        tail = "\n".join(lines[-60:])
        return text_result(f"Ошибка компиляции/рендера Remotion:\n{tail}", True)

    # 4. Пиксельная проверка слоя
    dur_sec = duration_ms / 1000.0
    try:
        frame_bboxes, overall_bbox = check_layer_pixels(out_mov, zone, duration_sec=dur_sec)
    except ValueError as exc:
        return text_result(f"Ошибка проверки слоя: {exc}", True)
    except Exception as exc:
        return text_result(f"Ошибка анализа альфа-канала слоя: {exc}", True)

    # 5. Композит через composite на последнюю версию
    new_name = f"{latest_name}-{name}"
    out_dir = job / "work" / new_name
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{new_name}.mp4"
    overlays = [
        {
            "name": name,
            "path": str(out_mov),
            "startMs": start_ms,
            "durationMs": duration_ms,
        }
    ]

    try:
        composite(src, overlays, dst)
    except Exception as exc:
        return text_result(f"Ошибка композита ffmpeg: {exc}", True)

    wf = words_for(src)
    if wf and wf.is_file():
        (out_dir / "words.json").write_bytes(wf.read_bytes())

    # 6. Проверка перекрытия лица face_overlap
    overlap_dir = out_dir / "vision_overlap"
    try:
        fo_res = face_overlap(dst, overlays, overlap_dir)
    except Exception as exc:
        return text_result(f"Ошибка проверки перекрытия лица: {exc}", True)

    max_face_overlap = float(fo_res.get("max") or 0.0)
    if max_face_overlap > 0.05:
        dst.unlink(missing_ok=True)
        bad_items = [it for it in fo_res.get("items") or [] if float(it.get("max_face_overlap") or 0.0) > 0.05]
        details = []
        for bit in bad_items:
            pct = round(bit["max_face_overlap"] * 100, 1)
            details.append(f"слой «{bit.get('name')}» на {bit.get('max_overlap_t', 0.0):.1f} с (перекрытие {pct}%)")

        face_zones = _get_face_zones(job, src, latest_name, art)
        avail = free_zones(face_zones or [], start_ms, start_ms + duration_ms, ["top", "middle", "bottom_safe"])
        if avail:
            hint_zones = f"Свободные зоны на этом интервале: {', '.join(avail)}."
        else:
            hint_zones = "Свободных зон на этом интервале нет: сдвинь элемент во времени."

        err_text = "Анимация закрывает лицо (> 5%):\n" + "\n".join(f"- {d}" for d in details) + \
                   f"\nПодсказка: {hint_zones}"
        return text_result(err_text, True)

    # 7. Регистрация артефакта и событие в state
    state.register_artifact(new_name, dst, kind="custom", viewed=False, seams=art.get("seams"), layer=name)
    state.event("custom_overlay", name=new_name, layer=name, startMs=start_ms, durationMs=duration_ms, zone=zone)

    return json_result({
        "video": rel(dst),
        "layer": {
            "name": name,
            "mov": rel(out_mov),
            "startMs": start_ms,
            "durationMs": duration_ms,
            "zone": zone,
            "bbox": frame_bboxes,
            "overall_bbox": overall_bbox,
        },
        "next": f'Посмотри: watch(video="{rel(dst)}"). Проверь слой в полном кадре.',
    })
