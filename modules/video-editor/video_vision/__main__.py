"""CLI entrypoint for video_vision module."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .analyzer import analyze


def main() -> int:
    parser = argparse.ArgumentParser(prog="video_vision", description="Universal Video Vision Harness")
    subparsers = parser.add_subparsers(dest="command", required=True)

    analyze_parser = subparsers.add_parser("analyze", help="Analyze video for faces, defects, loudness, and storyboard")
    analyze_parser.add_argument("video", help="Path to video file")
    analyze_parser.add_argument("--out", required=True, help="Output directory for analysis.json and sheets")
    analyze_parser.add_argument("--step", type=float, default=0.5, help="Sampling step in seconds (default: 0.5)")
    analyze_parser.add_argument("--words", default=None, help="Path to words/chunks json or tsv for storyboard labels")
    analyze_parser.add_argument("--overlays", default=None, help="Path to overlays json or list")
    analyze_parser.add_argument("--seams", default=None, help="Path to seams json or comma-separated timestamps")
    analyze_parser.add_argument("--canvas", default="1080x1920", help="Canvas resolution (default: 1080x1920)")
    analyze_parser.add_argument("--model", default=None, help="Path to face detector onnx model")
    analyze_parser.add_argument("--skip-sheets", action="store_true", help="Skip contact sheets generation")

    args = parser.parse_args()

    if args.command == "analyze":
        seams_list = None
        if args.seams:
            p_seams = Path(args.seams)
            if p_seams.is_file():
                try:
                    loaded = json.loads(p_seams.read_text(encoding="utf-8"))
                    seams_list = [float(x) for x in loaded]
                except Exception:
                    seams_list = []
            else:
                try:
                    seams_list = [float(x.strip()) for x in args.seams.split(",") if x.strip()]
                except ValueError:
                    seams_list = []

        try:
            res = analyze(
                video=args.video,
                out=args.out,
                step=args.step,
                words=args.words,
                overlays=args.overlays,
                seams=seams_list,
                canvas=args.canvas,
                model_path=args.model,
                skip_sheets=args.skip_sheets,
            )
            analysis_json = Path(args.out) / "analysis.json"
            print(str(analysis_json.resolve()))
            return 0
        except Exception as exc:
            print(f"video_vision_error: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
