"""Reels safe zone smoke test for all Remotion motion templates.

Validates that all motion templates render strictly within the safe zone:
x ∈ [84, 996], y ∈ [210, 1610]
under worst-case maxLength props and for all allowed zones per template.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image

from . import motion

# Reels safe zone: x ∈ [84, 996], y ∈ [210, 1610]
SAFE = (
    motion.SAFE_ZONE_REELS["x0"],
    motion.SAFE_ZONE_REELS["y0"],
    motion.SAFE_ZONE_REELS["x1"],
    motion.SAFE_ZONE_REELS["y1"],
)

LONG_WORDS = ["Самая", "популярная", "модель", "генерации", "видео", "сегодня", "это", "Seedance"]


def _make_karaoke_words() -> tuple[list[dict[str, Any]], int]:
    words = []
    t = 0
    for w in LONG_WORDS:
        words.append({"text": w, "startMs": t, "endMs": t + 280})
        t += 300
    return words, t + 200


KARAOKE_WORDS, KARAOKE_DUR = _make_karaoke_words()

# Every allowed zone for every template + maxLength worst-case props
SMOKE_CASES: list[dict[str, Any]] = [
    # 1. HookTitle (zones: top, middle)
    {
        "composition": "HookTitle",
        "props": {
            "lines": ["КАЖДАЯ МОДЕЛЬ И", "ИМЕЕТ СВОИ САМЫЕ", "СЛОЖНЫЕ ТОНКОСТИ"],
            "zone": "top",
            "style": "bold",
            "showBadge": True,
        },
        "durationMs": 1400,
    },
    {
        "composition": "HookTitle",
        "props": {
            "text": "ПОЧЕМУ ВАШ ПРОМПТ НЕ РАБОТАЕТ В 2026 ГОДУ И ЧТО С ЭТИМ ДЕЛАТЬ ДЛЯ ВАШЕГО РОСТА",
            "zone": "middle",
            "style": "warm-film",
            "showBadge": True,
        },
        "durationMs": 1400,
    },
    # 2. KaraokeCaptions (zone: captions)
    {
        "composition": "KaraokeCaptions",
        "props": {
            "words": KARAOKE_WORDS,
            "zone": "captions",
            "style": "bold",
            "showBadge": True,
        },
        "durationMs": KARAOKE_DUR,
    },
    {
        "composition": "KaraokeCaptions",
        "props": {
            "words": KARAOKE_WORDS,
            "zone": "captions",
            "style": "clean",
            "showBadge": False,
        },
        "durationMs": KARAOKE_DUR,
    },
    # 3. PunchWord (zones: top, middle)
    {
        "composition": "PunchWord",
        "props": {
            "text": "САМАЯ ЛУЧШАЯ МОДЕЛЬ В 2026 Г",
            "subtext": "ПОЛНЫЙ РАЗБОР АРХИТЕКТУРЫ И ВОЗМОЖНОСТЕЙ НЕЙРОСЕТИ ДЛЯ СОЗДАНИЯ КОНТЕНТА ОНЛАЙН",
            "zone": "top",
            "style": "yellow",
        },
        "durationMs": 1200,
    },
    {
        "composition": "PunchWord",
        "props": {
            "text": "ПОД КОНКРЕТНУЮ МОДЕЛЬ",
            "zone": "middle",
            "style": "bold",
        },
        "durationMs": 1200,
    },
    # 4. ListCard (zones: top, middle, bottom_safe)
    {
        "composition": "ListCard",
        "props": {
            "title": "ГЛАВНЫЕ ПРАВИЛА СОЗДАНИЯ ИДЕАЛЬНОГО СЦЕНАРИЯ ДЛЯ ВИДЕО REELS",
            "items": [
                {
                    "text": "Сценарий по проверенной структуре удержания внимания с первых секунд просмотра",
                    "startMs": 0,
                    "note": "Повышает глубину досмотра в два раза",
                },
                {
                    "text": "Динамичный визуальный монтаж без пауз и пустых моментов в кадре видеоролика",
                    "startMs": 250,
                    "note": "Устраняет желание свайпнуть дальше",
                },
                {
                    "text": "Яркая анимированная графика с поддержкой кириллических акцентных шрифтов",
                    "startMs": 500,
                    "note": "Улучшает запоминаемость ключевых мыслей",
                },
                {
                    "text": "Качественная выразительная озвучка естественным и чистым дикторским голосом",
                    "startMs": 750,
                    "note": "Создаёт профессиональное доверие зрителя",
                },
            ],
            "zone": "top",
            "style": "clean",
        },
        "durationMs": 1600,
    },
    {
        "composition": "ListCard",
        "props": {
            "title": "БЫСТРЫЙ ЧЕКЛИСТ",
            "items": [
                "Сценарий по структуре",
                "Монтаж без пауз",
                "Графика с кириллицей",
                "Озвучка голосом",
            ],
            "zone": "middle",
            "style": "bold",
        },
        "durationMs": 1600,
    },
    {
        "composition": "ListCard",
        "props": {
            "title": "ИТОГИ И ВЫВОДЫ",
            "items": [
                {"text": "Промпт готов к генерации", "startMs": 0},
                {"text": "Качество видео проверено", "startMs": 300},
            ],
            "zone": "bottom_safe",
            "style": "warm-film",
        },
        "durationMs": 1400,
    },
    # 5. Counter (zones: top, middle, bottom_safe)
    {
        "composition": "Counter",
        "props": {
            "fromValue": 0,
            "toValue": 9999,
            "prefix": "$",
            "suffix": "k",
            "label": "ЭКСПЕРТОВ УЖЕ ИСПОЛЬЗУЮТ НЕЙРОСЕТИ ДЛЯ СОЗДАНИЯ ВИДЕО В СЕТИ",
            "zone": "top",
            "style": "clean",
        },
        "durationMs": 1400,
    },
    {
        "composition": "Counter",
        "props": {
            "toValue": 90,
            "label": "людей не умеют писать промпты для видео",
            "zone": "middle",
            "style": "bold",
        },
        "durationMs": 1400,
    },
    {
        "composition": "Counter",
        "props": {
            "toValue": 100,
            "suffix": "%",
            "label": "РЕЗУЛЬТАТ",
            "zone": "bottom_safe",
            "style": "warm-film",
        },
        "durationMs": 1200,
    },
    # 6. LowerThird (zones: top, middle, bottom_safe)
    {
        "composition": "LowerThird",
        "props": {
            "title": "SEEDANCE 2 PRO ULTRA MAX",
            "subtitle": "САМАЯ ПОПУЛЯРНАЯ МОДЕЛЬ ГЕНЕРАЦИИ ВИДЕО",
            "zone": "top",
            "style": "bold",
        },
        "durationMs": 1400,
    },
    {
        "composition": "LowerThird",
        "props": {
            "title": "АНДРЕЙ СМИРНОВ",
            "subtitle": "AI-РЕЖИССЁР И ПРОДЮСЕР",
            "position": "center",
            "zone": "middle",
            "style": "clean",
        },
        "durationMs": 1400,
    },
    {
        "composition": "LowerThird",
        "props": {
            "title": "ВИДЕО-ЭДИТОР",
            "subtitle": "АВТОМАТИЧЕСКИЙ МОНТАЖ",
            "position": "left",
            "zone": "bottom_safe",
            "style": "warm-film",
        },
        "durationMs": 1200,
    },
    # 7. ProofFrame (zones: top, middle, bottom_safe)
    {
        "composition": "ProofFrame",
        "props": {
            "title": "ДОКУМЕНТАЦИЯ МОДЕЛИ ДЛЯ ГЕНЕРАЦИИ ВИДЕО — СТРУКТУРА ПРОМПТА И ПАРАМЕТРЫ РЕНДЕРА",
            "source": "DOCS.EXAMPLE.COM/PROMPTING-GUIDE/DETAILED-REFERENCE-MANUAL-2026-EDITION-ONLINE",
            "zone": "top",
            "style": "clean",
        },
        "durationMs": 1400,
    },
    {
        "composition": "ProofFrame",
        "props": {
            "title": "Документация модели Seedance 2 — структура промпта",
            "source": "docs.seedance.example/prompting-guide",
            "zone": "middle",
            "style": "bold",
        },
        "durationMs": 1400,
    },
    {
        "composition": "ProofFrame",
        "props": {
            "title": "ОТЧЁТ ЭКСПЕРТА 2026",
            "source": "SOURCE: BENCHMARK 2026",
            "zone": "bottom_safe",
            "style": "warm-film",
        },
        "durationMs": 1200,
    },
]


def run_smoke(
    out_dir: str | Path | None = None,
    runtime_json: str | Path | None = None,
    verbose: bool = False,
) -> list[dict[str, Any]]:
    """Runs Remotion overlay rendering sequentially under nice -n 15 and checks alpha bboxes."""
    base_tmp = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="motion-smoke-"))
    base_tmp.mkdir(parents=True, exist_ok=True)
    clean_base_on_exit = out_dir is None

    # Optional runtime.json override for installed bundle validation
    orig_render_entry = motion._render_entry
    if runtime_json:
        rj_path = Path(runtime_json)
        if rj_path.is_file():
            try:
                b_path = Path(json.loads(rj_path.read_text(encoding="utf-8")).get("bundle") or "")
                if (b_path / "index.html").is_file():
                    motion._render_entry = lambda: (b_path, True)
            except Exception:
                pass

    results: list[dict[str, Any]] = []

    try:
        for idx, case in enumerate(SMOKE_CASES):
            name = case["composition"]
            props = dict(case["props"])
            dur = int(case.get("durationMs", 1400))
            props.setdefault("durationMs", dur)
            zone = props.get("zone")

            case_dir = base_tmp / f"{idx:02d}_{name}_{zone}"
            case_dir.mkdir(parents=True, exist_ok=True)

            res_entry: dict[str, Any] = {
                "composition": name,
                "zone": zone,
                "bbox": None,
                "safe": SAFE,
                "ok": False,
                "error": None,
            }

            try:
                rendered = motion.render_overlay(
                    {"composition": name, "props": props, "durationMs": dur},
                    out_dir=case_dir,
                )
            except Exception as exc:  # noqa: BLE001
                res_entry["error"] = f"render_error: {exc}"
                results.append(res_entry)
                continue

            mov_path = rendered.get("path")
            if not mov_path or not Path(mov_path).is_file():
                res_entry["error"] = "missing_mov"
                results.append(res_entry)
                continue

            # Extract frames at 4 fps
            png_pattern = str(case_dir / "f_%03d.png")
            try:
                subprocess.run(
                    [
                        "nice", "-n", "15",
                        "ffmpeg", "-v", "error", "-y",
                        "-i", str(mov_path),
                        "-vf", "fps=4,alphaextract,format=gray",
                        png_pattern,
                    ],
                    check=True,
                    timeout=30,
                )
            except Exception as exc:  # noqa: BLE001
                res_entry["error"] = f"ffmpeg_error: {exc}"
                results.append(res_entry)
                continue

            frame_files = sorted(case_dir.glob("f_*.png"))
            boxes = []
            for fp in frame_files:
                try:
                    with Image.open(fp) as im:
                        b = im.convert("L").point(lambda v: 255 if v > 16 else 0).getbbox()
                        if b:
                            boxes.append(b)
                except Exception:
                    continue

            # Clean up intermediate frames to conserve disk space
            for fp in frame_files:
                try:
                    fp.unlink()
                except OSError:
                    pass

            if not boxes:
                res_entry["error"] = "empty_overlay"
                results.append(res_entry)
                continue

            x0 = min(b[0] for b in boxes)
            y0 = min(b[1] for b in boxes)
            x1 = max(b[2] for b in boxes)
            y1 = max(b[3] for b in boxes)
            res_entry["bbox"] = (x0, y0, x1, y1)

            ok = x0 >= SAFE[0] and y0 >= SAFE[1] and x1 <= SAFE[2] and y1 <= SAFE[3]
            res_entry["ok"] = ok
            if not ok:
                violations = []
                if x0 < SAFE[0]:
                    violations.append(f"x0={x0}<{SAFE[0]}")
                if y0 < SAFE[1]:
                    violations.append(f"y0={y0}<{SAFE[1]}")
                if x1 > SAFE[2]:
                    violations.append(f"x1={x1}>{SAFE[2]}")
                if y1 > SAFE[3]:
                    violations.append(f"y1={y1}>{SAFE[3]}")
                res_entry["error"] = f"safe_zone_violation: {', '.join(violations)}"

            results.append(res_entry)
            if verbose:
                status = "OK  " if res_entry["ok"] else "FAIL"
                comp = f"{res_entry['composition']:16s}"
                zone_str = f"zone={str(res_entry.get('zone')):11s}"
                bbox_str = f"bbox={res_entry.get('bbox')}"
                safe_str = f"safe={res_entry.get('safe')}"
                err_str = f" err={res_entry['error']}" if res_entry.get("error") and not res_entry["ok"] else ""
                print(f"{status} {comp} {zone_str} {bbox_str} {safe_str}{err_str}", flush=True)

    finally:
        motion._render_entry = orig_render_entry
        if clean_base_on_exit and base_tmp.exists():
            shutil.rmtree(base_tmp, ignore_errors=True)

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Reels safe zone smoke test for Remotion templates")
    parser.add_argument("--out-dir", default=None, help="Directory to save test outputs (default: temp)")
    parser.add_argument("--runtime-json", default=None, help="Path to runtime.json to test against")
    args = parser.parse_args()

    results = run_smoke(out_dir=args.out_dir, runtime_json=args.runtime_json, verbose=True)

    failed = sum(1 for r in results if not r["ok"])

    print(json.dumps({"total": len(results), "passed": len(results) - failed, "failed": failed}))
    return 1 if failed > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
