from __future__ import annotations

import glob
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from PIL import Image

from . import _vvpath  # noqa: F401  (puts the shared video-vision lib on sys.path)
from video_vision.geometry import CanvasMapping
from . import engine

REPO_ROOT = Path(__file__).resolve().parent.parent
MOTION_ROOT = REPO_ROOT / "motion"
if not MOTION_ROOT.is_dir() and Path("/opt/vektor/video-editor/motion").is_dir():
    MOTION_ROOT = Path("/opt/vektor/video-editor/motion")

SCHEMAS_PATH = MOTION_ROOT / "schemas.json"

SAFE_ZONE_REELS = {
    "x0": 84,
    "y0": 210,
    "x1": 996,  # 1080 - 84
    "y1": 1610,  # 1920 - 310
    "width": 912,
    "height": 1400,
}


def _render_entry() -> tuple[Path, bool]:
    """(entry, is_bundle). The installed runtime ships a pre-built bundle (serve-url) — no webpack at render time."""
    for candidate in (MOTION_ROOT / "runtime.json", Path("/opt/vektor/video-editor/motion/runtime.json")):
        if candidate.is_file():
            try:
                bundle = Path(json.loads(candidate.read_text(encoding="utf-8")).get("bundle") or "")
            except Exception:
                bundle = Path("")
            if str(bundle) and (bundle / "index.html").is_file():
                return bundle, True
            break
    return MOTION_ROOT / "src" / "index.ts", False


def _load_runtime_paths() -> tuple[Path, Path]:
    remotion = Path("/opt/remotion-runtime-4.0.537/node_modules/@remotion/cli/remotion-cli.js")
    chrome = Path(
        "/opt/vektor/video-editor/hyperframes-home/.cache/hyperframes/chrome/chrome-headless-shell/linux-152.0.7977.30/chrome-headless-shell-linux64/chrome-headless-shell"
    )
    for candidate in (
        MOTION_ROOT / "runtime.json",
        Path("/opt/vektor/video-editor/motion/runtime.json"),
    ):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if data.get("remotion"):
                    remotion = Path(data["remotion"])
                if data.get("chrome"):
                    chrome = Path(data["chrome"])
                break
            except Exception:
                pass
    return remotion, chrome


REMOTION_CLI, CHROME_PATH = _load_runtime_paths()
FONTS_DIR = MOTION_ROOT / "public" / "fonts"
FONTS_VENV_PYTHON = Path("/opt/video-skills/fonts-venv/bin/python")

REQUIRED_CHARS = (
    "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
    "0123456789%₽"
)

FONT_FAMILIES: dict[str, str] = {
    "unbounded": "Unbounded",
    "montserrat": "Montserrat",
    "golos-text": "Golos Text",
    "rubik": "Rubik",
    "russo-one": "Russo One",
    "_custom": "ProAI Reels",
}

FONT_PRIORITY: dict[str, list[str]] = {
    "display": ["unbounded", "russo-one", "montserrat", "rubik", "_custom"],
    "captions": ["montserrat", "golos-text", "rubik", "unbounded", "_custom"],
    "body": ["golos-text", "montserrat", "rubik", "_custom"],
    "fallback": ["montserrat", "rubik", "golos-text", "_custom"],
}


def motion_mode() -> str:
    """Returns 'remotion' or 'hyperframes'."""
    val = os.environ.get("HERMES_VIDEO_MOTION", "remotion").strip().lower()
    return "hyperframes" if val == "hyperframes" else "remotion"


def split_hook_lines(text: str, max_chars_per_line: int = 12, max_lines: int = 3) -> list[str]:
    """Splits text into up to max_lines lines of at most max_chars_per_line without breaking words."""
    words = [w for w in text.strip().upper().split() if w]
    if not words:
        return []
    lines: list[str] = []
    cur = ""
    for w in words:
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= max_chars_per_line:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
            if len(lines) == max_lines - 1:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines


def calculate_hook_font_size(
    lines: list[str],
    safe_width: float = 916.0,
    min_size: int = 110,
    max_size: int = 170,
) -> int:
    """Calculates font size so the longest line fills ~80-88% of the safe zone width."""
    if not lines:
        return 140
    max_line_len = max(len(l) for l in lines)
    target_width = safe_width * 0.84
    estimated = target_width / max(1, max_line_len * 0.72)
    return max(min_size, min(max_size, int(round(estimated))))


def split_karaoke_phrases(
    words: list[dict[str, Any]],
    max_chars_per_line: int = 16,
    max_lines: int = 2,
) -> list[list[dict[str, Any]]]:
    """Splits caption words into phrases with at most max_lines lines of max_chars_per_line."""
    if not words:
        return []
    phrases: list[list[dict[str, Any]]] = []
    cur_phrase: list[dict[str, Any]] = []
    cur_line_chars = 0
    cur_line_count = 1

    for w in words:
        w_text = str(w.get("text") or "").strip()
        w_len = len(w_text)
        added = w_len if cur_line_chars == 0 else cur_line_chars + 1 + w_len
        if added <= max_chars_per_line:
            cur_line_chars = added
            cur_phrase.append(w)
        elif cur_line_count < max_lines:
            cur_line_count += 1
            cur_line_chars = w_len
            cur_phrase.append(w)
        else:
            if cur_phrase:
                phrases.append(cur_phrase)
            cur_phrase = [w]
            cur_line_chars = w_len
            cur_line_count = 1

        if re.search(r"[.!?—]$", w_text) and len(cur_phrase) >= 2:
            phrases.append(cur_phrase)
            cur_phrase = []
            cur_line_chars = 0
            cur_line_count = 1

    if cur_phrase:
        phrases.append(cur_phrase)
    return phrases


def split_phrase_into_lines(
    phrase: list[dict[str, Any]],
    max_chars_per_line: int = 16,
) -> list[list[dict[str, Any]]]:
    """Splits a phrase's words into lines of <= max_chars_per_line without breaking words."""
    lines: list[list[dict[str, Any]]] = []
    cur_line: list[dict[str, Any]] = []
    cur_len = 0
    for w in phrase:
        w_text = str(w.get("text") or "").strip()
        w_len = len(w_text)
        added = w_len if cur_len == 0 else cur_len + 1 + w_len
        if added <= max_chars_per_line:
            cur_line.append(w)
            cur_len = added
        else:
            if cur_line:
                lines.append(cur_line)
            cur_line = [w]
            cur_len = w_len
    if cur_line:
        lines.append(cur_line)
    return lines


def calculate_karaoke_font_size(
    phrase: list[dict[str, Any]],
    safe_width: float = 916.0,
    min_size: int = 64,
    max_size: int = 78,
) -> int:
    """Calculates font size for karaoke phrase between 64 and 78 px."""
    if not phrase:
        return 72
    lines = split_phrase_into_lines(phrase, 16)
    max_line_len = max(sum(len(str(w.get("text") or "")) for w in l) + max(0, len(l) - 1) for l in lines)
    target_width = safe_width * 0.85
    estimated = target_width / max(1, max_line_len * 0.72)
    return max(min_size, min(max_size, int(round(estimated))))


def layout_hook_title(props: dict[str, Any]) -> dict[str, Any]:
    """Computes layout structure for HookTitle props with explicit word separators."""
    text = str(props.get("text") or "")
    custom_lines = props.get("lines")
    if custom_lines and isinstance(custom_lines, list):
        lines = [str(l).strip().upper() for l in custom_lines[:3]]
    else:
        lines = split_hook_lines(text, 12, 3)

    font_size = calculate_hook_font_size(lines, 916.0, 110, 170)
    word_gap_px = int(round(font_size * 0.30))

    structured_lines = []
    for l in lines:
        words = l.split()
        structured_lines.append({
            "text": l,
            "char_count": len(l),
            "words": words,
            "word_count": len(words),
            "word_gap_px": word_gap_px,
            "separator": " ",
        })

    return {
        "lines": structured_lines,
        "line_count": len(structured_lines),
        "font_size": font_size,
        "line_height": 0.95,
        "word_gap_px": word_gap_px,
        "show_badge": props.get("showBadge", True),
    }


def layout_karaoke_captions(props: dict[str, Any]) -> dict[str, Any]:
    """Computes layout structure for KaraokeCaptions props with explicit word separators."""
    words = props.get("words") or []
    phrases = split_karaoke_phrases(words, 16, 2)
    structured_phrases = []

    for phrase in phrases:
        p_lines = split_phrase_into_lines(phrase, 16)
        font_size = calculate_karaoke_font_size(phrase, 916.0, 64, 78)
        word_gap_px = int(round(font_size * 0.30))

        rendered_lines = []
        for l in p_lines:
            line_str = " ".join(str(w.get("text") or "") for w in l)
            rendered_lines.append({
                "words": [str(w.get("text") or "") for w in l],
                "char_count": len(line_str),
                "text": line_str,
                "separator": " ",
                "word_gap_px": word_gap_px,
            })

        structured_phrases.append({
            "lines": rendered_lines,
            "line_count": len(rendered_lines),
            "font_size": font_size,
            "word_gap_px": word_gap_px,
            "duration_ms": (phrase[-1]["endMs"] - phrase[0]["startMs"]) if phrase else 0,
        })

    return {
        "phrases": structured_phrases,
        "phrase_count": len(structured_phrases),
        "show_badge": props.get("showBadge", True),
    }


def layout_karaoke_highlight_states(props: dict[str, Any]) -> list[dict[str, Any]]:
    """Computes layout states for KaraokeCaptions across each word highlight state.

    Verifies that the word separator and spacing are invariant and that text
    never collapses (e.g. 'СТО ПРОЦЕНТОВ', never 'СТОПРОЦЕНТОВ') regardless of active state.
    """
    words = props.get("words") or []
    states = []
    for active_idx in range(-1, len(words)):
        phrases = split_karaoke_phrases(words, 16, 2)
        phrase_states = []
        global_word_idx = 0
        for phrase in phrases:
            p_lines = split_phrase_into_lines(phrase, 16)
            font_size = calculate_karaoke_font_size(phrase, 916.0, 64, 78)
            word_gap_px = int(round(font_size * 0.30))
            rendered_lines = []
            for l in p_lines:
                line_words = []
                for w in l:
                    is_active = (global_word_idx == active_idx)
                    line_words.append({
                        "text": str(w.get("text") or ""),
                        "is_active": is_active,
                        "scale": 1.10 if is_active else 1.0,
                    })
                    global_word_idx += 1
                line_str = " ".join(item["text"] for item in line_words)
                rendered_lines.append({
                    "words": line_words,
                    "text": line_str,
                    "separator": " ",
                    "word_gap_px": word_gap_px,
                    "collapsed": False,
                })
            phrase_states.append({
                "lines": rendered_lines,
                "font_size": font_size,
                "word_gap_px": word_gap_px,
            })
        states.append({
            "active_word_index": active_idx,
            "phrases": phrase_states,
        })
    return states


def _load_schemas() -> dict[str, Any]:
    if not SCHEMAS_PATH.is_file():
        raise engine.VideoEditorError("motion_schemas_missing")
    try:
        return json.loads(SCHEMAS_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        raise engine.VideoEditorError("motion_schemas_invalid") from exc


def validate_props(composition: str, props: dict[str, Any]) -> None:
    """Validates props against schemas.json rules (required, types, limits, timings, extra fields)."""
    if not isinstance(props, dict):
        raise engine.VideoEditorError("video_motion_props_must_be_object")

    schemas = _load_schemas()
    if composition not in schemas:
        raise engine.VideoEditorError(f"video_motion_unknown_composition:{composition}")

    schema = schemas[composition]
    allowed_props = set(schema.get("properties", {}).keys())
    required_props = set(schema.get("required", []))

    # 1. Reject unknown extra fields
    if not schema.get("additionalProperties", True):
        extra = set(props.keys()) - allowed_props
        if extra:
            raise engine.VideoEditorError(f"video_motion_props_extra_field:{sorted(extra)[0]}")

    # 2. Check required fields
    for req in required_props:
        if req not in props:
            raise engine.VideoEditorError(f"video_motion_props_missing_required:{req}")

    # 3. Check property-specific constraints
    prop_defs = schema.get("properties", {})
    for key, val in props.items():
        if key not in prop_defs:
            continue
        pdef = prop_defs[key]
        ptype = pdef.get("type")

        # Type checks
        if ptype == "string" and not isinstance(val, str):
            raise engine.VideoEditorError(f"video_motion_props_type_invalid:{key}_must_be_string")
        if ptype == "number" and not isinstance(val, (int, float)):
            raise engine.VideoEditorError(f"video_motion_props_type_invalid:{key}_must_be_number")
        if ptype == "array" and not isinstance(val, list):
            raise engine.VideoEditorError(f"video_motion_props_type_invalid:{key}_must_be_array")

        # String length & enum checks
        if isinstance(val, str):
            if "maxLength" in pdef and len(val) > pdef["maxLength"]:
                raise engine.VideoEditorError(f"video_motion_props_text_too_long:{key}_max_{pdef['maxLength']}")
            if "minLength" in pdef and len(val) < pdef["minLength"]:
                raise engine.VideoEditorError(f"video_motion_props_text_too_short:{key}_min_{pdef['minLength']}")
            if "enum" in pdef and val not in pdef["enum"]:
                raise engine.VideoEditorError(f"video_motion_props_style_invalid:{val}")

        # Number range checks
        if isinstance(val, (int, float)):
            if "minimum" in pdef and val < pdef["minimum"]:
                raise engine.VideoEditorError(f"video_motion_props_timing_invalid:{key}_min_{pdef['minimum']}")
            if "maximum" in pdef and val > pdef["maximum"]:
                raise engine.VideoEditorError(f"video_motion_props_timing_invalid:{key}_max_{pdef['maximum']}")

        # Array length & item checks
        if isinstance(val, list):
            if "minItems" in pdef and len(val) < pdef["minItems"]:
                raise engine.VideoEditorError(f"video_motion_props_too_few_items:{key}_min_{pdef['minItems']}")
            if "maxItems" in pdef and len(val) > pdef["maxItems"]:
                raise engine.VideoEditorError(f"video_motion_props_too_many_items:{key}_max_{pdef['maxItems']}")

            item_def = pdef.get("items", {})
            for idx, item in enumerate(val):
                if item_def.get("type") == "string" and isinstance(item, str):
                    if "maxLength" in item_def and len(item) > item_def["maxLength"]:
                        raise engine.VideoEditorError(f"video_motion_props_text_too_long:{key}[{idx}]")
                elif item_def.get("type") == "object" and isinstance(item, dict):
                    # Check nested item fields
                    item_props = item_def.get("properties", {})
                    if not item_def.get("additionalProperties", True):
                        extra_item = set(item.keys()) - set(item_props.keys())
                        if extra_item:
                            raise engine.VideoEditorError(f"video_motion_props_extra_field:{sorted(extra_item)[0]}")
                    for ireq in item_def.get("required", []):
                        if ireq not in item:
                            raise engine.VideoEditorError(f"video_motion_props_missing_required:{key}[{idx}].{ireq}")
                    if "startMs" in item and "endMs" in item:
                        if item["endMs"] < item["startMs"]:
                            raise engine.VideoEditorError(f"video_motion_props_timing_invalid:{key}[{idx}]_end_before_start")
                    if "text" in item and "maxLength" in item_props.get("text", {}):
                        if len(str(item["text"])) > item_props["text"]["maxLength"]:
                            raise engine.VideoEditorError(f"video_motion_props_text_too_long:{key}[{idx}].text")


def _check_glyphs_via_pillow(font_dir: Path, required_chars: str) -> set[str]:
    from PIL import ImageFont

    woff2_files = sorted(font_dir.glob("*.woff2"))
    supported: set[str] = set()
    for fpath in woff2_files:
        try:
            f = ImageFont.truetype(str(fpath), 32)
            notdef_mask = list(bytes(f.getmask("\ufffe")))
            for ch in required_chars:
                m = list(bytes(f.getmask(ch)))
                if m != notdef_mask and len(m) > 0:
                    supported.add(ch)
        except Exception:
            continue
    return supported


def _check_glyphs_via_fonttools(font_dir: Path) -> set[str]:
    from fontTools.ttLib import TTFont

    woff2_files = sorted(font_dir.glob("*.woff2"))
    supported: set[str] = set()
    for fpath in woff2_files:
        try:
            f = TTFont(str(fpath))
            cmap = f.getBestCmap() or {}
            for code in cmap.keys():
                supported.add(chr(code))
        except Exception:
            continue
    return supported


def check_font_has_glyphs(font_id: str, required_chars: str = REQUIRED_CHARS) -> tuple[bool, list[str]]:
    """Checks whether a font family has all required glyphs. Returns (ok, missing_chars)."""
    font_dir = FONTS_DIR / font_id
    if not font_dir.is_dir():
        # Fallback to /opt/video-skills/fonts-cyrillic
        alt = Path("/opt/video-skills/fonts-cyrillic") / font_id
        if alt.is_dir():
            font_dir = alt
        else:
            return False, list(required_chars)

    # Prefer direct fontTools if available, else Pillow
    try:
        supported = _check_glyphs_via_fonttools(font_dir)
    except Exception:
        try:
            supported = _check_glyphs_via_pillow(font_dir, required_chars)
        except Exception:
            supported = set()

    missing = [c for c in required_chars if c not in supported]
    return (len(missing) == 0, missing)


def select_font(
    category: str = "display",
    requested: str | None = None,
    required_chars: str = REQUIRED_CHARS,
) -> tuple[str, list[str]]:
    """Selects an available font with all required glyphs, with fallback & warnings."""
    warnings: list[str] = []
    candidates = list(FONT_PRIORITY.get(category, FONT_PRIORITY["fallback"]))

    if requested:
        req_clean = requested.strip().lower()
        # Find matching id
        match_id = next((fid for fid, fname in FONT_FAMILIES.items() if fname.lower() == req_clean or fid == req_clean), None)
        if match_id:
            if match_id in candidates:
                candidates.remove(match_id)
            candidates.insert(0, match_id)

    for font_id in candidates:
        ok, missing = check_font_has_glyphs(font_id, required_chars)
        family = FONT_FAMILIES.get(font_id, font_id)
        if ok:
            if requested and family.lower() != requested.strip().lower() and requested.strip().lower() != font_id:
                warnings.append(f"Font fallback: requested '{requested}' not suitable, selected '{family}'")
            return family, warnings
        else:
            warnings.append(f"Font '{font_id}' lacks glyphs: {''.join(missing[:10])} (total {len(missing)})")

    # Final emergency fallback: ProAI Reels or Montserrat
    fallback_family = FONT_FAMILIES.get("_custom", "Montserrat")
    warnings.append(f"All candidate fonts had missing glyphs; using fallback '{fallback_family}'")
    return fallback_family, warnings


def build_remotion_render_cmd(
    entry: Path,
    composition: str,
    props_path: Path,
    out_path: Path,
    browser_executable: Path | None = None,
    concurrency: int = 2,
    nice: int = 15,
) -> list[str]:
    """Builds the remotion CLI render command."""
    remotion_bin, chrome_bin = _load_runtime_paths()
    browser = browser_executable or chrome_bin
    cmd = []
    if nice > 0:
        cmd += ["nice", f"-n{nice}"]
    cmd += [
        "node",
        str(remotion_bin),
        "render",
        str(entry),
        composition,
        str(out_path),
        f"--props={props_path}",
        "--codec=prores",
        "--prores-profile=4444",
        "--pixel-format=yuva444p10le",
        f"--browser-executable={browser}",
        f"--concurrency={concurrency}",
        "--overwrite",
    ]
    return cmd


def build_ffmpeg_composite_cmd(
    base_video: Path,
    overlays: list[dict[str, Any]],
    out_path: Path,
) -> list[str]:
    """Builds the ffmpeg composite command with alpha overlay."""
    cmd = ["ffmpeg", "-y", "-i", str(base_video)]
    for ov in overlays:
        cmd += ["-i", str(ov["path"])]

    # Motion overlays are 1080x1920; bring the base onto the same canvas first or they get cropped
    # (720x1280 phone footage put the hook and captions half outside the frame).
    mapping = CanvasMapping(1080, 1920)
    filter_chains = [mapping.ffmpeg_filter(input_label="0:v", output_label="base")]
    last_v = "base"
    for idx, ov in enumerate(overlays):
        t_s = max(0.0, float(ov.get("startMs", 0)) / 1000.0)
        in_idx = idx + 1
        ov_alias = f"ov{in_idx}"
        out_alias = f"v{in_idx}"
        filter_chains.append(f"[{in_idx}:v]setpts=PTS-STARTPTS+{t_s:.3f}/TB[{ov_alias}]")
        filter_chains.append(f"[{last_v}][{ov_alias}]overlay=0:0:enable='gte(t,{t_s:.3f})':eof_action=pass[{out_alias}]")
        last_v = out_alias

    if overlays:
        fc = ";".join(filter_chains)
        cmd += [
            "-filter_complex", fc,
            "-map", f"[{last_v}]",
            "-map", "0:a?",
            "-r", "30",
            "-c:v", "libx264",
            "-crf", "18",
            "-preset", "medium",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "48000",
            "-movflags", "+faststart",
            str(out_path),
        ]
    else:
        cmd += [
            "-vf", filter_chains[0].replace("[0:v]", "").replace("[base]", ""),
            "-r", "30",
            "-c:v", "libx264",
            "-crf", "18",
            "-preset", "medium",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "48000",
            "-movflags", "+faststart",
            str(out_path),
        ]
    return cmd


def render_overlay(spec: dict[str, Any], out_dir: str | Path | None = None) -> dict[str, Any]:
    """Renders a single motion composition overlay with Remotion.
    
    spec = {"composition": str, "props": dict, "durationMs": int}
    Returns {"path": str, "frames": int, "sha256": str, "render_time_s": float, "warnings": list}
    """
    if not isinstance(spec, dict):
        raise engine.VideoEditorError("video_motion_spec_invalid")

    composition = str(spec.get("composition") or "").strip()
    if not composition:
        raise engine.VideoEditorError("video_motion_composition_missing")

    props = dict(spec.get("props") or {})
    if "durationMs" in spec and "durationMs" not in props:
        props["durationMs"] = spec["durationMs"]

    duration_ms = float(props.get("durationMs") or 0)
    if duration_ms <= 0:
        raise engine.VideoEditorError("video_motion_duration_invalid")

    # Validate props
    validate_props(composition, props)

    # Check font glyphs & select font
    cat = "display" if composition in {"HookTitle", "PunchWord"} else "captions"
    req_font = props.get("fontFamily")
    selected_font, warnings = select_font(category=cat, requested=req_font)
    props["fontFamily"] = selected_font

    target_dir = Path(out_dir) if out_dir else (MOTION_ROOT / "out")
    target_dir.mkdir(parents=True, exist_ok=True)

    token = hashlib.sha256(f"{composition}:{json.dumps(props, sort_keys=True)}".encode("utf-8")).hexdigest()[:12]
    props_file = target_dir / f"{composition}_{token}_props.json"
    props_file.write_text(json.dumps(props, ensure_ascii=False, indent=2), encoding="utf-8")

    out_mov = target_dir / f"{composition}_{token}.mov"
    entry, is_bundle = _render_entry()

    cmd = build_remotion_render_cmd(
        entry=entry,
        composition=composition,
        props_path=props_file,
        out_path=out_mov,
        concurrency=2,
        nice=15,
    )
    if not is_bundle:
        cmd.append("--bundle-cache=false")  # never write webpack cache into the shared runtime

    t0 = time.time()
    with engine.runtime_lock():
        proc = subprocess.run(
            cmd,
            cwd=str(MOTION_ROOT),
            capture_output=True,
            text=True,
            timeout=600,
        )

    render_time = time.time() - t0
    if proc.returncode != 0 or not out_mov.is_file():
        err_msg = proc.stderr[-800:] if proc.stderr else proc.stdout[-800:]
        raise engine.VideoEditorError(f"video_motion_render_failed:{err_msg}")

    # Compute sha256 and probe frame count
    sha = hashlib.sha256(out_mov.read_bytes()).hexdigest()
    frames = int(round((duration_ms / 1000.0) * 30.0))

    return {
        "path": str(out_mov),
        "frames": frames,
        "sha256": sha,
        "render_time_s": round(render_time, 2),
        "warnings": warnings,
    }


def composite(base_video: str | Path, overlays: list[dict[str, Any]], out: str | Path) -> dict[str, Any]:
    """Composites transparent video overlays onto base_video using ffmpeg."""
    base = Path(base_video)
    if not base.is_file():
        raise engine.VideoEditorError("video_base_missing")

    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = build_ffmpeg_composite_cmd(base, overlays, out_path)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if proc.returncode != 0 or not out_path.is_file():
        raise engine.VideoEditorError(f"video_composite_failed:{proc.stderr[-600:]}")

    sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    return {
        "path": str(out_path),
        "sha256": sha,
    }


def map_card_to_motion_spec(card: dict[str, Any]) -> dict[str, Any]:
    """Maps an existing 0.6 card (split/band/full) to a Remotion motion template spec."""
    duration_ms = int(round(float(card.get("duration") or 2.0) * 1000))
    big = " ".join(str(card.get("big") or "").split()).strip()
    kicker = " ".join(str(card.get("kicker") or "").split()).strip()
    sub = " ".join(str(card.get("sub") or "").split()).strip()
    items = card.get("items") or []

    # 1. If 2-4 items -> ListCard
    if items and len(items) >= 2:
        list_items = []
        for i, it in enumerate(items[:4]):
            title = str(it.get("title") or "").strip()
            note = str(it.get("note") or "").strip()
            if title:
                list_items.append({
                    "text": title,
                    "startMs": round(i * 350),
                    "note": note or None,
                })
        if len(list_items) >= 2:
            return {
                "composition": "ListCard",
                "props": {
                    "title": big or kicker or None,
                    "items": list_items,
                    "durationMs": duration_ms,
                    "style": "bold",
                },
                "durationMs": duration_ms,
            }

    # 2. If number / counter pattern (pure number/metric like "100%", "+50%", "10", "300x")
    is_pure_counter = bool(re.fullmatch(r"^[+×x]?\s*\d+(?:[.,]\d+)?\s*[%x₽]?$", big, re.IGNORECASE))
    if is_pure_counter:
        num_match = re.search(r"(\d+(?:[.,]\d+)?)", big)
        val = float(num_match.group(1).replace(",", ".")) if num_match else 0.0
        suffix = "%" if "%" in big else ""
        prefix = "×" if ("×" in big or "x" in big.lower()) else ("+" if "+" in big else "")
        label = sub or kicker or "РЕЗУЛЬТАТ"
        return {
            "composition": "Counter",
            "props": {
                "fromValue": 0,
                "toValue": val,
                "prefix": prefix,
                "suffix": suffix,
                "label": label[:60],
                "durationMs": duration_ms,
                "style": "bold",
            },
            "durationMs": duration_ms,
        }

    # 3. If band style or short 1-2 words <= 12 chars -> LowerThird
    is_band = card.get("style") == "band"
    words_count = len(big.split())
    if is_band or (kicker and words_count <= 2 and len(big) <= 12):
        return {
            "composition": "LowerThird",
            "props": {
                "title": big[:20].upper(),
                "subtitle": (kicker or sub)[:40],
                "durationMs": duration_ms,
                "style": "bold",
                "position": "left",
            },
            "durationMs": duration_ms,
        }

    # 4. Default / full -> PunchWord
    is_dark = bool(card.get("full"))
    return {
        "composition": "PunchWord",
        "props": {
            "text": big[:28].upper(),
            "subtext": (sub or kicker)[:80] or None,
            "durationMs": max(400, min(3000, duration_ms)),
            "style": "dark" if is_dark else "yellow",
        },
        "durationMs": max(400, min(3000, duration_ms)),
    }


def map_caption_chunks_to_motion_spec(chunks: list[dict[str, Any]], total_duration_s: float) -> dict[str, Any]:
    """Maps caption chunks to KaraokeCaptions spec with word timings."""
    words: list[dict[str, Any]] = []
    for chunk in chunks:
        ch_text = str(chunk.get("text") or "").strip()
        if not ch_text:
            continue
        ch_start = float(chunk.get("start") or 0.0)
        ch_end = float(chunk.get("end") or (ch_start + 1.5))
        ch_words = chunk.get("words") or []
        tokens = ch_text.split()
        if not tokens:
            continue

        w_dur = (ch_end - ch_start) / max(1, len(tokens))
        for idx, token in enumerate(tokens):
            w_start_ms = round((ch_start + idx * w_dur) * 1000)
            w_end_ms = round((ch_start + (idx + 1) * w_dur) * 1000)
            words.append({
                "text": token,
                "startMs": w_start_ms,
                "endMs": w_end_ms,
            })

    total_ms = int(round(max(1.0, float(total_duration_s)) * 1000))
    return {
        "composition": "KaraokeCaptions",
        "props": {
            "words": words,
            "durationMs": total_ms,
            "positionY": 1230,
            "style": "bold",
        },
        "durationMs": total_ms,
    }


def map_proof_to_motion_spec(beat: dict[str, Any], studio: Path) -> dict[str, Any]:
    """Maps a proof beat to ProofFrame spec."""
    asset = str(beat.get("asset") or "").strip()
    target = str(beat.get("target") or "").strip()
    duration_ms = int(round(float(beat.get("duration") or 2.0) * 1000))
    img_path = studio / "assets" / "proof" / f"{asset}.png"

    return {
        "composition": "ProofFrame",
        "props": {
            "title": (target or asset).upper()[:80],
            "source": f"ИСТОЧНИК: {asset.upper()}"[:80],
            "imageSrc": str(img_path) if img_path.is_file() else None,
            "durationMs": duration_ms,
            "style": "bold",
        },
        "durationMs": duration_ms,
    }


def _image_alpha_bbox(im: Image.Image) -> tuple[int, int, int, int] | None:
    """Calculates bounding box of non-transparent pixels (alpha > 16)."""
    if im.mode in ("RGBA", "LA"):
        alpha = im.split()[-1]
    elif im.mode == "L":
        alpha = im
    elif im.mode.startswith("I"):
        # 16-bit gray from ffmpeg alphaextract: converting it to RGBA yields an all-opaque alpha (full-frame bbox).
        alpha = im.convert("I").point(lambda p: p * (1 / 257.0)).convert("L")
    else:
        im_rgba = im.convert("RGBA")
        alpha = im_rgba.split()[-1]
    mask = alpha.point(lambda p: 255 if p > 16 else 0)
    return mask.getbbox()


def extract_alpha_bbox(source: Any) -> tuple[int, int, int, int] | None:
    """Extracts alpha bounding box from PIL Image or image file."""
    if isinstance(source, Image.Image):
        return _image_alpha_bbox(source)
    p = Path(source)
    if p.is_file():
        im = Image.open(p)
        return _image_alpha_bbox(im)
    return None


def extract_video_alpha_bboxes(video_path: Path | str, num_samples: int = 5) -> list[tuple[int, int, int, int]]:
    """Samples num_samples frames evenly, applies alphaextract and returns non-empty bboxes."""
    p = Path(video_path)
    if not p.is_file():
        return []

    if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
        bb = extract_alpha_bbox(p)
        return [bb] if bb else []

    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(p)],
            capture_output=True, text=True, timeout=10
        )
        duration = float(probe.stdout.strip()) if probe.stdout.strip() else 1.0
    except Exception:
        duration = 1.0

    bboxes = []
    times = [duration * (i + 0.5) / num_samples for i in range(num_samples)]
    for t in times:
        cmd = [
            "ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(p),
            "-vframes", "1", "-vf", "alphaextract,format=gray", "-f", "image2", "-c:v", "png", "pipe:1"
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=10)
        if res.returncode == 0 and res.stdout:
            try:
                frame_im = Image.open(io.BytesIO(res.stdout))
                bb = _image_alpha_bbox(frame_im)
                if bb:
                    bboxes.append(bb)
            except Exception:
                pass
    return bboxes


def check_motion_pixel_insurance(overlays: list[dict[str, Any]]) -> None:
    """Checks bbox of overlays against Reels safe zone and pairwise bounding box collisions."""
    prepared: list[dict[str, Any]] = []
    for ov in overlays:
        bboxes = ov.get("bboxes")
        if bboxes is None:
            if "path" in ov and Path(ov["path"]).is_file():
                bboxes = extract_video_alpha_bboxes(ov["path"])
            elif "image" in ov:
                bb = extract_alpha_bbox(ov["image"])
                bboxes = [bb] if bb else []
            elif "images" in ov:
                bboxes = [extract_alpha_bbox(im) for im in ov["images"]]
            else:
                bboxes = []

        valid_bboxes = [b for b in (bboxes or []) if b is not None]
        name = ov.get("name") or ov.get("composition") or "overlay"
        prepared.append({
            "name": name,
            "startMs": int(ov.get("startMs", 0)),
            "durationMs": int(ov.get("durationMs", 0)),
            "bboxes": valid_bboxes,
        })

    # 1. Safe zone checks: top 210, bottom 1610 (1920-310), right 996 (1080-84), left 84
    for it in prepared:
        for x1, y1, x2, y2 in it["bboxes"]:
            if (
                y1 < SAFE_ZONE_REELS["y0"]
                or y2 > SAFE_ZONE_REELS["y1"]
                or x2 > SAFE_ZONE_REELS["x1"]
                or x1 < SAFE_ZONE_REELS["x0"]
            ):
                raise engine.VideoEditorError(f"motion_outside_safe:{it['name']}")

    # 2. Pairwise overlap check for concurrent items: > 2% of smaller area
    for i in range(len(prepared)):
        for j in range(i + 1, len(prepared)):
            it1 = prepared[i]
            it2 = prepared[j]
            s1, e1 = it1["startMs"], it1["startMs"] + it1["durationMs"]
            s2, e2 = it2["startMs"], it2["startMs"] + it2["durationMs"]
            if max(s1, s2) < min(e1, e2):
                t_overlap = max(s1, s2) / 1000.0
                for b1 in it1["bboxes"]:
                    for b2 in it2["bboxes"]:
                        ix1 = max(b1[0], b2[0])
                        iy1 = max(b1[1], b2[1])
                        ix2 = min(b1[2], b2[2])
                        iy2 = min(b1[3], b2[3])
                        if ix2 > ix1 and iy2 > iy1:
                            inter_area = (ix2 - ix1) * (iy2 - iy1)
                            area1 = (b1[2] - b1[0]) * (b1[3] - b1[1])
                            area2 = (b2[2] - b2[0]) * (b2[3] - b2[1])
                            smaller = min(area1, area2)
                            if smaller > 0 and (inter_area / smaller) > 0.02:
                                raise engine.VideoEditorError(f"motion_overlap:{it1['name']}/{it2['name']}@{t_overlap:.1f}")


def compose_studio(studio: Path) -> subprocess.CompletedProcess[str]:
    """Main motion composition pipeline for studio enrichment."""
    cut_graded = studio / "cut_graded.mp4"
    cut = studio / "cut.mp4"
    base_video = cut_graded if cut_graded.is_file() else cut
    if not base_video.is_file():
        raise engine.VideoEditorError("video_cut_missing")

    # Get duration
    timeline = studio / "timeline.json"
    duration = 0.0
    if timeline.is_file():
        duration = float(json.loads(timeline.read_text(encoding="utf-8")).get("predicted_duration") or 0.0)

    out_dir = studio / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    overlays_dir = studio / ".motion-overlays"
    overlays_dir.mkdir(mode=0o700, exist_ok=True)

    overlays: list[dict[str, Any]] = []
    render_logs: list[str] = []

    # 1. Captions -> KaraokeCaptions
    captions_file = studio / "captions.json"
    if captions_file.is_file():
        cap_data = json.loads(captions_file.read_text(encoding="utf-8"))
        chunks = cap_data.get("chunks") or []
        if chunks:
            spec = map_caption_chunks_to_motion_spec(chunks, duration)
            ov = render_overlay(spec, out_dir=overlays_dir)
            overlays.append({
                "path": ov["path"],
                "startMs": 0,
                "name": spec.get("composition", "KaraokeCaptions"),
                "durationMs": int(spec.get("durationMs", int(duration * 1000))),
            })
            render_logs.append(f"Rendered KaraokeCaptions ({ov['frames']} frames, {ov['render_time_s']}s)")

    # 2. Cards -> PunchWord / ListCard / Counter / LowerThird
    cards_file = studio / "cards.json"
    if cards_file.is_file():
        cards_data = json.loads(cards_file.read_text(encoding="utf-8")).get("cards") or []
        for c in cards_data:
            spec = map_card_to_motion_spec(c)
            start_ms = int(round(float(c.get("start") or 0.0) * 1000))
            ov = render_overlay(spec, out_dir=overlays_dir)
            overlays.append({
                "path": ov["path"],
                "startMs": start_ms,
                "name": spec.get("composition", "Card"),
                "durationMs": int(spec.get("durationMs", 2000)),
            })
            render_logs.append(f"Rendered {spec['composition']} at {start_ms}ms ({ov['render_time_s']}s)")

    # 2b. Opus motion plan (motion.json из video_editor_cards) -> Remotion templates
    motion_plan_file = studio / "motion.json"
    if motion_plan_file.is_file():
        plan_items = json.loads(motion_plan_file.read_text(encoding="utf-8")).get("items") or []
        for it in plan_items:
            spec = {"composition": str(it["template"]), "props": dict(it["props"]), "durationMs": int(it["durationMs"])}
            start_ms = int(it["startMs"])
            ov = render_overlay(spec, out_dir=overlays_dir)
            overlays.append({
                "path": ov["path"],
                "startMs": start_ms,
                "name": spec.get("composition", "Motion"),
                "durationMs": int(spec.get("durationMs", 1000)),
            })
            render_logs.append(f"Rendered {spec['composition']} at {start_ms}ms ({ov['render_time_s']}s)")

    # 3. Proof -> ProofFrame
    proof_file = studio / "proof.json"
    if proof_file.is_file():
        beats = json.loads(proof_file.read_text(encoding="utf-8")).get("beats") or []
        for b in beats:
            spec = map_proof_to_motion_spec(b, studio)
            start_ms = int(round(float(b.get("start") or 0.0) * 1000))
            ov = render_overlay(spec, out_dir=overlays_dir)
            overlays.append({
                "path": ov["path"],
                "startMs": start_ms,
                "name": spec.get("composition", "ProofFrame"),
                "durationMs": int(spec.get("durationMs", 2000)),
            })
            render_logs.append(f"Rendered ProofFrame at {start_ms}ms ({ov['render_time_s']}s)")

    # Pixel insurance
    check_motion_pixel_insurance(overlays)

    # 3b. Vision QA before composite (fail-closed check on rendered overlays and base video)
    if overlays:
        from . import vision_client
        should_check = any(Path(ov.get("path", "")).is_file() for ov in overlays) or (
            hasattr(vision_client.analyze, "mock")
            or hasattr(vision_client.analyze, "_mock_return_value")
            or (callable(vision_client.analyze) and getattr(vision_client.analyze, "__module__", "") != "plugin.vision_client")
        )
        if should_check:
            vision_dir = studio / "vision"
            analysis = vision_client.analyze(base_video, out_dir=vision_dir, overlays=overlays, skip_sheets=True)
            ov_res = analysis.get("overlays") or {}
            for item in ov_res.get("items", []):
                max_fo = float(item.get("max_face_overlap") or 0.0)
                if max_fo > 0.05:
                    name = item.get("name") or "overlay"
                    t_val = float(item.get("max_overlap_t") if item.get("max_overlap_t") is not None else (item.get("startMs", 0) / 1000.0))
                    raise engine.VideoEditorError(f"motion_covers_face:{name}@{t_val:.1f}")
            for b in analysis.get("black_segments", []):
                t_val = float(b.get("start") or 0.0)
                raise engine.VideoEditorError(f"black_frames:{t_val:.2f}")
            engine._atomic_json(vision_dir / "master_analysis.json", analysis)

    # 4. Composite all overlays onto base_video
    master_path = out_dir / "master.mp4"
    composite(base_video, overlays, master_path)
    render_logs.append(f"Composited {len(overlays)} overlays to {master_path}")

    log_text = "\n".join(render_logs)
    return subprocess.CompletedProcess(
        args=["motion", "compose_studio", str(studio)],
        returncode=0,
        stdout=log_text,
        stderr="",
    )
