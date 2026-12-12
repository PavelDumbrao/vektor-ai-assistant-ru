"""Storyboard contact sheet generation and cut seam visual strips."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageStat

FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
)
SYSTEM_FONT = next((f for f in FONT_PATHS if os.path.exists(f)), None)


def _load_words(words_input: Any) -> list[tuple[float, float, str]]:
    if not words_input:
        return []
    if isinstance(words_input, (str, Path)):
        p = Path(words_input)
        if not p.is_file():
            return []
        if p.suffix == ".tsv":
            out = []
            for line in p.read_text(encoding="utf-8").splitlines():
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 4 and not line.startswith("#") and parts[2] != "-":
                    try:
                        out.append((float(parts[0]), float(parts[1]), f"[{parts[2]}] {parts[3]}"))
                    except ValueError:
                        pass
            return out
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return _load_words(d)
        except Exception:
            return []

    if isinstance(words_input, dict):
        if "words" in words_input and isinstance(words_input["words"], list):
            ws = words_input["words"]
            return [
                (float(w["start"]), float(w["end"]), str(w.get("text") or ""))
                for w in ws if isinstance(w, dict) and "start" in w and "end" in w
            ]
        if "chunks" in words_input and isinstance(words_input["chunks"], list):
            out = []
            for chunk in words_input["chunks"]:
                if not isinstance(chunk, dict):
                    continue
                if "words" in chunk and isinstance(chunk["words"], list):
                    for w in chunk["words"]:
                        if isinstance(w, dict) and "start" in w and "end" in w:
                            out.append((float(w["start"]), float(w["end"]), str(w.get("text") or "")))
                elif "start" in chunk and "end" in chunk:
                    out.append((float(chunk["start"]), float(chunk["end"]), str(chunk.get("text") or "")))
            return out

    if isinstance(words_input, list):
        out = []
        for item in words_input:
            if isinstance(item, (tuple, list)) and len(item) >= 3:
                try:
                    out.append((float(item[0]), float(item[1]), str(item[2])))
                except (ValueError, TypeError):
                    pass
            elif isinstance(item, dict) and "start" in item and "end" in item:
                try:
                    out.append((float(item["start"]), float(item["end"]), str(item.get("text") or "")))
                except (ValueError, TypeError):
                    pass
        return out

    return []


def _probe_duration(video_path: str | Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "csv=p=0",
        str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(proc.stdout.strip())


def build_sheets(
    video: str | Path,
    out_dir: str | Path,
    words: Any = None,
    step: float | None = 0.5,
    cols: int = 4,
    rows: int = 3,
    width: int = 270,
) -> list[str]:
    """Generates full storyboard contact sheets every 0.5s (or 1.0s if >72s).
    
    Each sheet contains cols x rows frames labeled with timestamp and spoken words.
    Returns list of paths to generated sheet_NN.jpg files.
    """
    video_path = Path(video).resolve()
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")

    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    dur = _probe_duration(video_path)
    if dur <= 0:
        return []

    # Auto-step per spec: 0.5s up to 72s, 1.0s if longer
    actual_step = 1.0 if dur > 72.0 else 0.5
    if step is not None and step > 0:
        actual_step = step

    word_items = _load_words(words)

    times = []
    t = 0.0
    while t < dur - 1e-6:
        times.append(round(t, 3))
        t += actual_step

    if not times:
        return []

    tmp_dir = tempfile.mkdtemp(prefix="f05-")
    tmp = Path(tmp_dir)
    generated_sheets: list[str] = []

    try:
        # Extract frames and draw label
        for i, ts in enumerate(times):
            spoken = [w for s, e, w in word_items if s - 0.05 <= ts <= e + 0.05]
            label_text = f"{ts:6.2f}s" + (("  " + " ".join(spoken))[:34] if spoken else ("  —" if word_items else ""))
            frame_file = tmp / f"f{i:05d}.jpg"

            vf = f"scale={width}:-2"
            label_txt_file = tmp / f"l{i:05d}.txt"
            label_txt_file.write_text(label_text, encoding="utf-8")

            if SYSTEM_FONT:
                vf += (
                    f",drawbox=x=0:y=ih-28:w=iw:h=28:color=black@0.72:t=fill,"
                    f"drawtext=fontfile='{SYSTEM_FONT}':textfile='{label_txt_file}':x=6:y=h-22:fontsize=15:fontcolor=white"
                )

            cmd = [
                "ffmpeg", "-v", "error", "-y",
                "-ss", f"{ts:.3f}",
                "-i", str(video_path),
                "-frames:v", "1",
                "-vf", vf,
                str(frame_file),
            ]
            subprocess.run(cmd, check=True, capture_output=True)

        per_sheet = cols * rows
        # Remove old sheet files
        for old in out_path.glob("sheet_*.jpg"):
            try:
                old.unlink()
            except OSError:
                pass

        sheet_idx = 0
        for n in range(0, len(times), per_sheet):
            batch = sorted(tmp.glob("f*.jpg"))[n:n + per_sheet]
            if not batch:
                continue
            sub_dir = tmp / f"b{n}"
            sub_dir.mkdir(parents=True, exist_ok=True)
            for k, f in enumerate(batch):
                shutil.copy(f, sub_dir / f"{k:03d}.jpg")

            sheet_out = out_path / f"sheet_{sheet_idx:02d}.jpg"
            tile_cmd = [
                "ffmpeg", "-v", "error", "-y",
                "-framerate", "1",
                "-i", str(sub_dir / "%03d.jpg"),
                "-vf", f"tile={cols}x{rows}:padding=4:color=0x3a3a3a",
                "-frames:v", "1",
                str(sheet_out),
            ]
            subprocess.run(tile_cmd, check=True, capture_output=True)
            if sheet_out.is_file():
                generated_sheets.append(str(sheet_out))
                sheet_idx += 1

        # Write index.tsv
        index_file = out_path / "index.tsv"
        lines = ["t\twords\tframe"]
        for i, ts in enumerate(times):
            spoken = [w for s, e, w in word_items if s - 0.05 <= ts <= e + 0.05]
            w_str = " ".join(spoken)
            lines.append(f"{ts:.2f}\t{w_str}\tf{i:05d}.jpg")
        index_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return generated_sheets


def build_cut_strips(
    video: str | Path,
    out_path: str | Path,
    cuts: list[float],
    width: int = 110,
) -> str | None:
    """Creates a strip of frames around each cut (-0.2, -0.1, -1/30, 0, 1/30, 0.1, 0.2s).
    
    Detects solid/black frames (luma stddev < 6) and highlights them in red.
    Returns path to out_path or None if cuts is empty.
    """
    clean_cuts = [float(c) for c in cuts if float(c) >= 0]
    if not clean_cuts:
        return None

    video_path = Path(video).resolve()
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")

    out_file = Path(out_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)

    tw = int(width)
    th = round(tw * 16 / 9)
    offs = [-0.2, -0.1, -1.0 / 30.0, 0.0, 1.0 / 30.0, 0.1, 0.2]

    img = Image.new("RGB", (60 + tw * len(offs), th * len(clean_cuts)), "black")
    draw = ImageDraw.Draw(img)

    tmp_dir = tempfile.mkdtemp(prefix="cut-strip-")
    try:
        font = None
        if SYSTEM_FONT:
            try:
                font = ImageFont.truetype(SYSTEM_FONT, 10)
            except Exception:
                font = ImageFont.load_default()
        else:
            font = ImageFont.load_default()

        for i, c in enumerate(clean_cuts):
            draw.text((4, i * th + 4), f"{c:.2f}", fill="yellow", font=font)
            for j, o in enumerate(offs):
                f_path = os.path.join(tmp_dir, f"{i}_{j}.png")
                sample_t = max(0.0, c + o)
                cmd = [
                    "ffmpeg", "-v", "error", "-y",
                    "-ss", f"{sample_t:.3f}",
                    "-i", str(video_path),
                    "-frames:v", "1",
                    "-vf", f"scale={tw}:{th}",
                    f_path,
                ]
                try:
                    subprocess.run(cmd, check=True, capture_output=True)
                    if os.path.isfile(f_path):
                        with Image.open(f_path) as im:
                            rgb_im = im.convert("RGB")
                            img.paste(rgb_im, (60 + j * tw, i * th))
                            spread = ImageStat.Stat(rgb_im.convert("L")).stddev[0]
                            label = f"{o:+.2f}" + (" SOLID" if spread < 6 else "")
                            color = "red" if spread < 6 else "white"
                            draw.text((60 + j * tw + 3, i * th + th - 13), label, fill=color, font=font)
                except Exception:
                    pass

        img.save(str(out_file), quality=85)
        return str(out_file)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
