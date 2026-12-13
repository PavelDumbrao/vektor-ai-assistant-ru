"""tests/test_custom.py — тесты для инструмента studio/tools/custom.py."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import pytest

from studio import state
from studio.tools.common import ffprobe
from studio.tools.custom import (
    build_custom_project,
    check_layer_pixels,
    custom_overlay,
    render_custom_project,
)
from studio.tools.remotion import load_runtime
from studio.tools.server import tool_names


def test_tool_names():
    """tool_names() содержит mcp__studio__custom_overlay после render_graphics."""
    names = tool_names()
    assert "mcp__studio__custom_overlay" in names
    idx_gfx = names.index("mcp__studio__render_graphics")
    idx_custom = names.index("mcp__studio__custom_overlay")
    assert idx_custom == idx_gfx + 1


def test_build_custom_project(tmp_path):
    """Сборка проекта: все файлы на месте, index.ts содержит durationInFrames: 54 для 1800 мс, props подставлены."""
    project_dir = tmp_path / "custom_test"
    tsx = 'export default ({value}: {value: number}) => React.createElement("div", null, String(value));'
    props = {"value": 90}

    build_custom_project(project_dir, tsx=tsx, duration_ms=1800, props=props)

    # 1. Проверяем наличие всех файлов
    assert (project_dir / "package.json").is_file()
    assert (project_dir / "tsconfig.json").is_file()
    assert (project_dir / "node_modules").is_dir()
    assert (project_dir / "remotion.config.ts").is_file()
    assert (project_dir / "src" / "Custom.tsx").is_file()
    assert (project_dir / "src" / "index.ts").is_file()

    # 2. package.json содержит private: true
    pkg = json.loads((project_dir / "package.json").read_text(encoding="utf-8"))
    assert pkg.get("private") is True

    # 3. remotion.config.ts настраивает png для альфа-канала
    config_content = (project_dir / "remotion.config.ts").read_text(encoding="utf-8")
    assert 'Config.setVideoImageFormat("png")' in config_content

    # 4. Custom.tsx содержит исходный tsx
    assert (project_dir / "src" / "Custom.tsx").read_text(encoding="utf-8") == tsx

    # 5. index.ts содержит durationInFrames: 54 (1800 мс * 30 fps / 1000) и подставленные props
    index_content = (project_dir / "src" / "index.ts").read_text(encoding="utf-8")
    assert "durationInFrames: 54" in index_content
    assert '"value": 90' in index_content
    assert "width: 1080" in index_content
    assert "height: 1920" in index_content


def _create_synthetic_mov(dst: Path, box: tuple[int, int, int, int] | None = None, duration: float = 1.0) -> Path:
    """Создаёт тестовый ProRes 4444 .mov (1080x1920) с прозрачным фоном и опциональным прямоугольником."""
    cmd = [
        "nice", "-n", "10", "ffmpeg", "-nostdin", "-y",
        "-f", "lavfi", "-i", f"color=c=black@0.0:s=1080x1920:d={duration},format=rgba",
    ]
    if box:
        x, y, w, h = box
        cmd.extend([
            "-f", "lavfi", "-i", f"color=c=yellow@1.0:s={w}x{h}:d={duration},format=rgba",
            "-filter_complex", f"[0:v][1:v]overlay={x}:{y}",
        ])
    cmd.extend([
        "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
        str(dst)
    ])
    subprocess.run(cmd, check=True, capture_output=True)
    return dst


def test_pixel_check_synthetic(tmp_path):
    """Пиксельная проверка на синтетических .mov:

    - прозрачный холст + цветной прямоугольник в top -> ok;
    - прямоугольник на y=900 при zone=top -> ошибка «вне зоны»;
    - полностью прозрачный -> «слой пустой».
    """
    # 1. Прямоугольник в зоне top (210–620): x 200..600, y 300..500
    top_ok_mov = tmp_path / "top_ok.mov"
    _create_synthetic_mov(top_ok_mov, box=(200, 300, 400, 200))
    frame_bboxes, overall = check_layer_pixels(top_ok_mov, zone="top", duration_sec=1.0)
    assert len(frame_bboxes) == 5
    assert overall[0] >= 60 and overall[2] <= 1020  # Safe zone X с допуском
    assert overall[1] >= 210 - 24 and overall[3] <= 620 + 24  # Top zone Y с допуском

    # 2. Прямоугольник на y=900 (middle) при zone=top -> ошибка «вне зоны»
    y900_mov = tmp_path / "y900.mov"
    _create_synthetic_mov(y900_mov, box=(200, 900, 400, 200))
    with pytest.raises(ValueError) as excinfo:
        check_layer_pixels(y900_mov, zone="top", duration_sec=1.0)
    err_text = str(excinfo.value)
    assert "вне зоны" in err_text
    assert "уменьши/сдвинь элемент внутри композиции: холст 1080×1920, рисуй в области x 84–996, y 210–620" in err_text

    # 3. Полностью прозрачный холст -> «слой пустой»
    empty_mov = tmp_path / "empty.mov"
    _create_synthetic_mov(empty_mov, box=None)
    with pytest.raises(ValueError) as excinfo:
        check_layer_pixels(empty_mov, zone="top", duration_sec=1.0)
    assert "слой пустой" in str(excinfo.value)


def test_live_render_custom_overlay(tmp_path):
    """Живой рендер (если runtime.json доступен, иначе skip):

    компонент export default ({value}) => React.createElement("div", {style: {position: "absolute", left: 200, top: 300, fontSize: 160, color: "yellow", fontWeight: 900}}, String(value) + "%"),
    600 мс → .mov есть, формат prores/yuva444p10le, bbox в top. Засечь время.
    """
    runtime_p = Path("/opt/vektor/video-editor/motion/runtime.json")
    if not runtime_p.is_file():
        pytest.skip("runtime.json недоступен")
    try:
        rt = load_runtime(runtime_p)
    except Exception as exc:
        pytest.skip(f"Рантайм Remotion недоступен: {exc}")

    tsx = (
        'import React from "react";\n'
        'export default ({value}: {value: any}) => React.createElement("div", '
        '{style: {position: "absolute", left: 200, top: 300, fontSize: 160, color: "yellow", fontWeight: 900}}, '
        'String(value) + "%");\n'
    )
    proj_dir = tmp_path / "live_custom_proj"
    build_custom_project(proj_dir, tsx=tsx, duration_ms=600, props={"value": 90})

    out_mov = tmp_path / "live_custom.mov"

    t0 = time.time()
    proc = render_custom_project(proj_dir, out_mov, runtime=rt)
    elapsed = time.time() - t0
    print(f"\n[LIVE RENDER] Время живого рендера (сборка webpack + рендер): {elapsed:.2f} с")

    assert proc.returncode == 0, f"Рендер завершился с ошибкой: {proc.stderr}"
    assert out_mov.is_file()
    assert out_mov.stat().st_size > 0

    # Проверка формата prores / yuva444p10le
    probe_info = ffprobe(out_mov)
    v_stream = next((s for s in probe_info.get("streams", []) if s.get("codec_type") == "video"), None)
    assert v_stream is not None
    assert v_stream.get("codec_name") == "prores"
    assert "yuva" in v_stream.get("pix_fmt", "")

    # Проверка bbox в top
    frame_bboxes, overall = check_layer_pixels(out_mov, zone="top", duration_sec=0.6)
    assert len(frame_bboxes) == 5
    assert overall[0] >= 84 - 24
    assert overall[2] <= 996 + 24
    assert overall[1] >= 210 - 24
    assert overall[3] <= 620 + 24


def test_compilation_error(tmp_path, monkeypatch):
    """Ошибка компиляции (tsx = export default = () -> is_error, текст содержит stderr."""
    runtime_p = Path("/opt/vektor/video-editor/motion/runtime.json")
    if not runtime_p.is_file():
        pytest.skip("runtime.json недоступен")
    try:
        load_runtime(runtime_p)
    except Exception as exc:
        pytest.skip(f"Рантайм Remotion недоступен: {exc}")

    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    cut_dir = tmp_path / "work" / "cut"
    cut_dir.mkdir(parents=True)
    video = cut_dir / "cut.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=1080x1920:d=1", "-c:v", "libx264", str(video)], check=True, capture_output=True)
    state.register_artifact("cut", video)

    res = asyncio.run(custom_overlay.handler({
        "name": "badcomp",
        "tsx": "export default = (",
        "startMs": 0,
        "durationMs": 600,
        "zone": "top",
    }))

    assert res.get("is_error") is True
    text = res["content"][0]["text"]
    assert "Ошибка компиляции/рендера Remotion" in text
    assert ("SyntaxError" in text or "error" in text.lower() or "webpack" in text.lower())


def test_custom_overlay_no_latest(tmp_path, monkeypatch):
    """custom_overlay возвращает ошибку, если нет смонтированной версии в state."""
    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    res = asyncio.run(custom_overlay.handler({
        "name": "c1",
        "tsx": "export default () => null",
        "startMs": 0,
        "durationMs": 600,
        "zone": "top",
    }))
    assert res.get("is_error") is True
    assert "нет версии: сначала cut" in res["content"][0]["text"]


def test_custom_overlay_face_overlap_rejects(tmp_path, monkeypatch):
    """custom_overlay удаляет mp4 и возвращает ошибку с подсказкой свободных зон при face_overlap > 0.05."""
    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    cut_dir = tmp_path / "work" / "cut"
    cut_dir.mkdir(parents=True)
    video = cut_dir / "cut.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=1080x1920:d=1", "-c:v", "libx264", str(video)], check=True, capture_output=True)
    state.register_artifact("cut", video)

    vision_dir = cut_dir / "vision"
    vision_dir.mkdir(parents=True)
    (vision_dir / "analysis.json").write_text(json.dumps({"face_zones": [
        {"startMs": 0, "endMs": 1000, "zones": ["middle"]}
    ]}), encoding="utf-8")

    from studio.tools import custom
    # Мокаем рендер и проверку пикселей слоя
    monkeypatch.setattr(custom, "render_custom_project", lambda proj, mov, runtime=None: subprocess.CompletedProcess(args=[], returncode=0))
    mov_file = tmp_path / "work" / "custom" / "testlayer" / "testlayer.mov"
    mov_file.parent.mkdir(parents=True, exist_ok=True)
    mov_file.write_bytes(b"dummy_mov")

    monkeypatch.setattr(custom, "check_layer_pixels", lambda mov, zone, duration_sec=None: ([[200, 300, 500, 450]], [200, 300, 500, 450]))
    def _mock_composite(base, overlays, out):
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"dummy_mp4")

    monkeypatch.setattr(custom, "composite", _mock_composite)
    monkeypatch.setattr(custom, "face_overlap", lambda vid, overlays, out_dir: {
        "max": 0.18,
        "items": [{"name": "testlayer", "max_face_overlap": 0.18, "max_overlap_t": 0.5}],
    })

    args = {
        "name": "testlayer",
        "tsx": "export default () => null",
        "startMs": 100,
        "durationMs": 800,
        "zone": "top",
    }
    res = asyncio.run(custom_overlay.handler(args))
    assert res.get("is_error") is True
    err_text = res["content"][0]["text"]
    assert "Анимация закрывает лицо (> 5%)" in err_text
    assert "18.0%" in err_text
    assert "Свободные зоны" in err_text
    assert "top" in err_text
    assert "bottom_safe" in err_text

    # Проверяем, что итоговый mp4 удалён
    out_mp4 = tmp_path / "work" / "cut-testlayer" / "cut-testlayer.mp4"
    assert not out_mp4.exists()


def test_custom_overlay_success(tmp_path, monkeypatch):
    """custom_overlay успешно накладывает слой, регистрирует артефакт и событие."""
    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    cut_dir = tmp_path / "work" / "cut"
    cut_dir.mkdir(parents=True)
    video = cut_dir / "cut.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=1080x1920:d=1", "-c:v", "libx264", str(video)], check=True, capture_output=True)
    state.register_artifact("cut", video, seams=[100])

    words_file = cut_dir / "words.json"
    words_file.write_text(json.dumps({"words": [{"text": "тест", "start": 0.0, "end": 0.5}]}), encoding="utf-8")

    from studio.tools import custom
    monkeypatch.setattr(custom, "render_custom_project", lambda proj, mov, runtime=None: subprocess.CompletedProcess(args=[], returncode=0))
    mov_file = tmp_path / "work" / "custom" / "box" / "box.mov"
    mov_file.parent.mkdir(parents=True, exist_ok=True)
    mov_file.write_bytes(b"dummy_mov")

    monkeypatch.setattr(custom, "check_layer_pixels", lambda mov, zone, duration_sec=None: ([[200, 300, 500, 450]], [200, 300, 500, 450]))

    def _mock_composite(base, overlays, out):
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"dummy_mp4")

    monkeypatch.setattr(custom, "composite", _mock_composite)
    monkeypatch.setattr(custom, "face_overlap", lambda vid, overlays, out_dir: {"max": 0.0, "items": []})

    args = {
        "name": "box",
        "tsx": "export default () => null",
        "startMs": 0,
        "durationMs": 500,
        "zone": "top",
    }
    res = asyncio.run(custom_overlay.handler(args))
    assert res.get("is_error") is not True
    data = json.loads(res["content"][0]["text"])
    assert data["video"] == "work/cut-box/cut-box.mp4"
    assert data["layer"]["name"] == "box"
    assert data["layer"]["mov"] == "work/custom/box/box.mov"
    assert "Посмотри: watch" in data["next"]

    st = state.load()
    assert "cut-box" in st["artifacts"]
    assert st["latest"] == "cut-box"
    assert st["artifacts"]["cut-box"]["kind"] == "custom"
    assert st["artifacts"]["cut-box"]["layer"] == "box"
    assert st["artifacts"]["cut-box"]["seams"] == [100]
    assert any(e["kind"] == "custom_overlay" and e["layer"] == "box" for e in st["events"])
    assert (tmp_path / "work" / "cut-box" / "words.json").is_file()
