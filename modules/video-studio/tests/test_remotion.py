"""tests/test_remotion.py — тесты для studio/tools/remotion.py."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import pytest

from studio import state
from studio.tools.common import ffprobe, video_info
from studio.tools.graphics import render_graphics
from studio.tools.remotion import (
    build_composite_cmd,
    build_render_cmd,
    caption_layers,
    composite,
    load_runtime,
    render_overlay,
)


def test_build_render_cmd():
    """Проверяет точный состав аргументов команды рендера слоя Remotion."""
    mock_runtime = {
        "remotion": "/opt/mock/remotion-cli.js",
        "chrome": "/opt/mock/chrome-headless-shell",
        "bundle": "/opt/mock/bundle",
    }
    cmd = build_render_cmd("PunchWord", "props.json", "out.mov", runtime=mock_runtime)
    expected = [
        "nice", "-n", "10",
        "node",
        "/opt/mock/remotion-cli.js",
        "render",
        "/opt/mock/bundle",
        "PunchWord",
        "out.mov",
        "--props=props.json",
        "--codec=prores",
        "--prores-profile=4444",
        "--pixel-format=yuva444p10le",
        "--browser-executable=/opt/mock/chrome-headless-shell",
        "--concurrency=2",
        "--overwrite",
    ]
    assert cmd == expected


def test_build_composite_cmd():
    """Проверяет точный состав аргументов композита ffmpeg: фильтр, порядок слоёв, enable, -map 0:a?."""
    base = Path("base.mp4")
    overlays = [
        {"path": Path("a.mov"), "startMs": 1000, "durationMs": 2000},
        {"path": Path("b.mov"), "startMs": 3500, "durationMs": 1500},
    ]
    out = Path("out.mp4")
    cmd = build_composite_cmd(base, overlays, out)

    assert cmd[0] == "ffmpeg"
    assert "-nostdin" in cmd
    assert "-y" in cmd

    # Порядок входных файлов: base, затем a.mov, затем b.mov
    i_indices = [idx for idx, val in enumerate(cmd) if val == "-i"]
    assert len(i_indices) == 3
    assert cmd[i_indices[0] + 1] == "base.mp4"
    assert cmd[i_indices[1] + 1] == "a.mov"
    assert cmd[i_indices[2] + 1] == "b.mov"

    fc_idx = cmd.index("-filter_complex") + 1
    fc = cmd[fc_idx]

    # Базовый холст 1080x1920
    assert "[0:v]scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1[base]" in fc
    # Слой 1: 1.0 с, длительность 2.0 с (до 3.0 с)
    assert "[1:v]setpts=PTS-STARTPTS+1.000/TB[o1]" in fc
    assert "[base][o1]overlay=0:0:enable='between(t,1.000,3.000)':eof_action=pass[v1]" in fc
    # Слой 2: 3.5 с, длительность 1.5 с (до 5.0 с)
    assert "[2:v]setpts=PTS-STARTPTS+3.500/TB[o2]" in fc
    assert "[v1][o2]overlay=0:0:enable='between(t,3.500,5.000)':eof_action=pass[v2]" in fc

    # Маппинг последнего видеопотока и аудио
    map_indices = [idx for idx, val in enumerate(cmd) if val == "-map"]
    assert [cmd[m + 1] for m in map_indices] == ["[v2]", "0:a?"]

    # Флаги кодирования
    assert "-r" in cmd and cmd[cmd.index("-r") + 1] == "30"
    assert "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "libx264"
    assert "-crf" in cmd and cmd[cmd.index("-crf") + 1] == "18"
    assert "-preset" in cmd and cmd[cmd.index("-preset") + 1] == "medium"
    assert "-pix_fmt" in cmd and cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"
    assert "-c:a" in cmd and cmd[cmd.index("-c:a") + 1] == "aac"
    assert "-b:a" in cmd and cmd[cmd.index("-b:a") + 1] == "192k"
    assert "-ar" in cmd and cmd[cmd.index("-ar") + 1] == "48000"
    assert "-movflags" in cmd and cmd[cmd.index("-movflags") + 1] == "+faststart"
    assert cmd[-1] == "out.mp4"


def test_caption_layers_two_chunks():
    """2 чанка → один слой с относительными startMs."""
    chunks = [
        {
            "start": 1.0,
            "end": 2.0,
            "duration": 1.0,
            "text": "Привет мир",
            "words": [{"text": "Привет", "emphasis": False}, {"text": "мир", "emphasis": True}],
        },
        {
            "start": 2.5,
            "end": 3.5,
            "duration": 1.0,
            "text": "это тест",
            "words": [{"text": "это", "emphasis": False}, {"text": "тест", "emphasis": False}],
        },
    ]
    words = [
        {"text": "Привет", "start": 1.0, "end": 1.4},
        {"text": "мир", "start": 1.5, "end": 1.9},
        {"text": "это", "start": 2.5, "end": 2.9},
        {"text": "тест", "start": 3.0, "end": 3.4},
    ]
    layers = caption_layers(chunks, style="bold", duration_ms=5000, words=words)

    assert len(layers) == 1
    layer = layers[0]
    assert layer["template"] == "KaraokeCaptions"
    assert layer["startMs"] == 1000
    props_words = layer["props"]["words"]
    assert len(props_words) == 4

    # Времена относительно начала слоя (1000 мс)
    assert props_words[0]["text"] == "Привет"
    assert props_words[0]["startMs"] == 0
    assert props_words[0]["endMs"] == 400

    assert props_words[1]["text"] == "мир"
    assert props_words[1]["startMs"] == 500
    assert props_words[1]["endMs"] == 900

    assert props_words[2]["text"] == "это"
    assert props_words[2]["startMs"] == 1500
    assert props_words[2]["endMs"] == 1900

    assert props_words[3]["text"] == "тест"
    assert props_words[3]["startMs"] == 2000
    assert props_words[3]["endMs"] == 2400


def test_caption_layers_400_words():
    """400 слов → несколько слоёв, границы между чанками, в каждом ≤180 слов."""
    chunks = []
    words = []
    t = 0.0
    for i in range(100):
        c_words = []
        for j in range(4):
            w_text = f"word_{i}_{j}"
            c_words.append({"text": w_text, "emphasis": False})
            words.append({"text": w_text, "start": round(t, 2), "end": round(t + 0.2, 2)})
            t += 0.25
        chunks.append({
            "start": round(t - 1.0, 2),
            "end": round(t - 0.05, 2),
            "duration": 0.95,
            "text": f"chunk {i}",
            "words": c_words,
        })

    duration_ms = int(t * 1000) + 1000
    layers = caption_layers(chunks, style="clean", duration_ms=duration_ms, max_words=180, words=words)

    assert len(layers) > 1
    total_words = 0
    for layer in layers:
        w_count = len(layer["props"]["words"])
        assert w_count <= 180
        assert w_count > 0
        # Первое слово каждого слоя имеет startMs == 0 относительно начала слоя
        assert layer["props"]["words"][0]["startMs"] == 0
        total_words += w_count

    assert total_words == 400


def test_composite_synthetic(tmp_path):
    """composite на синтетике: base testsrc2 720x1280 2с + слой prores 4444 yuva444p10le → 1080x1920 2с с видео и аудио."""
    base = tmp_path / "base.mp4"
    layer = tmp_path / "layer.mov"
    out = tmp_path / "out.mp4"

    # Базовое видео 720x1280 2с со звуком
    cmd_base = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=720x1280:d=2",
        "-f", "lavfi", "-i", "sine=frequency=1000:duration=2",
        "-c:v", "libx264", "-c:a", "aac",
        str(base),
    ]
    subprocess.run(cmd_base, check=True, capture_output=True)

    # Прозрачный слой ProRes 4444 1080x1920 1с
    cmd_layer = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=red@0.0:s=1080x1920:d=1",
        "-pix_fmt", "yuva444p10le",
        "-c:v", "prores_ks", "-profile:v", "4444",
        str(layer),
    ]
    subprocess.run(cmd_layer, check=True, capture_output=True)

    overlays = [{"path": layer, "startMs": 500, "durationMs": 1000}]
    res_out = composite(base, overlays, out)

    assert res_out.is_file()
    info = video_info(res_out)
    assert info["width"] == 1080
    assert info["height"] == 1920
    assert abs(info["duration"] - 2.0) <= 0.1
    assert info["has_audio"] is True


def test_render_overlay_live(tmp_path):
    """render_overlay живой рендер PunchWord 600мс: проверка prores/yuva и кэша повторного вызова."""
    runtime_p = Path("/opt/vektor/video-editor/motion/runtime.json")
    if not runtime_p.is_file():
        pytest.skip("/opt/vektor/video-editor/motion/runtime.json недоступен")

    try:
        rt = load_runtime(runtime_p)
    except Exception as exc:
        pytest.skip(f"Рантайм Remotion недоступен: {exc}")

    props = {"text": "ТЕСТ", "style": "yellow", "zone": "top", "durationMs": 600}

    t0 = time.time()
    mov = render_overlay("PunchWord", props, tmp_path, runtime=rt)
    elapsed = time.time() - t0
    print(f"\nВремя живого рендера PunchWord: {elapsed:.2f} с")

    assert mov.is_file()
    assert mov.stat().st_size > 0

    probe_data = ffprobe(mov)
    v_stream = next((s for s in probe_data.get("streams", []) if s.get("codec_type") == "video"), None)
    assert v_stream is not None
    assert v_stream.get("codec_name") == "prores"
    assert "yuva" in v_stream.get("pix_fmt", "")

    # Повторный вызов: файл переиспользуется, mtime не меняется
    mtime1 = mov.stat().st_mtime_ns
    mov2 = render_overlay("PunchWord", props, tmp_path, runtime=rt)
    mtime2 = mov2.stat().st_mtime_ns

    assert mov == mov2
    assert mtime1 == mtime2


def test_render_graphics_no_latest(tmp_path, monkeypatch):
    """render_graphics возвращает ошибку, если нет смонтированной версии в state."""
    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    res = asyncio.run(render_graphics.handler({"plan": {}}))
    assert res.get("is_error") is True
    assert "нет версии: сначала cut" in res["content"][0]["text"]


def test_render_graphics_invalid_plan(tmp_path, monkeypatch):
    """render_graphics проверяет план до рендера и возвращает ошибку при невалидном плане."""
    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    cut_dir = tmp_path / "work" / "cut"
    cut_dir.mkdir(parents=True)
    video = cut_dir / "cut.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=1080x1920:d=1", "-c:v", "libx264", str(video)], check=True, capture_output=True)
    state.register_artifact("cut", video)

    vision_dir = cut_dir / "vision"
    vision_dir.mkdir(parents=True)
    (vision_dir / "analysis.json").write_text(json.dumps({"face_zones": []}), encoding="utf-8")
    (cut_dir / "words.json").write_text(json.dumps({"words": [{"text": "ТЕСТ", "start": 0.0, "end": 0.5}]}), encoding="utf-8")

    # Невалидный план: несуществующий шаблон
    res = asyncio.run(render_graphics.handler({"plan": {"items": [{"template": "NoSuchTemplate", "startMs": 0, "durationMs": 1000}]}}))
    assert res.get("is_error") is True
    assert "Ошибки в плане графики" in res["content"][0]["text"]
    assert "NoSuchTemplate" in res["content"][0]["text"]


def test_render_graphics_face_overlap_rejects(tmp_path, monkeypatch):
    """render_graphics удаляет mp4 и возвращает ошибку, если графика перекрывает лицо > 5%."""
    monkeypatch.setenv("STUDIO_JOB", str(tmp_path))
    cut_dir = tmp_path / "work" / "cut"
    cut_dir.mkdir(parents=True)
    video = cut_dir / "cut.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=1080x1920:d=1", "-c:v", "libx264", str(video)], check=True, capture_output=True)
    state.register_artifact("cut", video)

    vision_dir = cut_dir / "vision"
    vision_dir.mkdir(parents=True)
    (vision_dir / "analysis.json").write_text(json.dumps({"face_zones": []}), encoding="utf-8")
    (cut_dir / "words.json").write_text(json.dumps({"words": [{"text": "ТЕСТ", "start": 0.0, "end": 0.5}]}), encoding="utf-8")

    from studio.tools import graphics
    monkeypatch.setattr(graphics, "render_overlay", lambda tmpl, props, out_dir, runtime=None: Path("/dev/null"))
    monkeypatch.setattr(graphics, "composite", lambda base, overlays, out: out.write_bytes(b"dummy"))
    monkeypatch.setattr(graphics, "face_overlap", lambda vid, overlays, out_dir: {
        "max": 0.15,
        "items": [{"name": "PunchWord", "max_face_overlap": 0.15, "max_overlap_t": 0.5}],
    })

    plan = {
        "captions": {"enabled": False},
        "items": [
            {"template": "PunchWord", "startMs": 0, "durationMs": 600, "props": {"text": "ТЕСТ", "zone": "top", "style": "yellow"}},
        ],
    }
    res = asyncio.run(render_graphics.handler({"plan": plan}))
    assert res.get("is_error") is True
    assert "Графика закрывает лицо" in res["content"][0]["text"]
    assert "15.0%" in res["content"][0]["text"]

    # Проверяем, что итоговый mp4 удалён
    out_mp4 = tmp_path / "work" / "cut-gfx" / "cut-gfx.mp4"
    assert not out_mp4.exists()



def test_layer_collisions_from_pairwise():
    from studio.tools.graphics import layer_collisions
    assert layer_collisions({"pairwise": [{"item1": "HookTitle", "item2": "PunchWord", "t": 0.5, "overlap_ratio": 0.41}]}) == ["HookTitle × PunchWord на 0.5 с (41%)"]
    assert layer_collisions({"pairwise": [{"item1": "a", "item2": "b", "t": 1, "overlap_ratio": 0.01}]}) == []
    assert layer_collisions({}) == []
