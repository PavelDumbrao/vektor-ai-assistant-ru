"""graphics: render motion graphics overlays on top of the latest cut/sound using Remotion templates."""
from __future__ import annotations

import json
import re
from pathlib import Path

from claude_agent_sdk import tool

from .. import config, plan, state
from .common import ToolError, canvas_for, job_path, json_result, rel, run, text_result, video_info
from .remotion import caption_layers, composite, face_overlap, render_overlay
from .watch import words_for


def _latest() -> tuple[str, dict] | None:
    st = state.load()
    name = st.get("latest")
    art = (st.get("artifacts") or {}).get(name or "")
    return (name, art) if art else None


def layer_collisions(fo_res: dict, threshold: float = 0.02) -> list[str]:
    """Pairwise overlay collisions from video-vision (> threshold of the smaller layer's area)."""
    out = []
    for p in (fo_res.get("pairwise") or []):
        try:
            ratio = float(p.get("overlap_ratio") or 0.0)
        except (TypeError, ValueError):
            continue
        if ratio > threshold:
            out.append(f"{p.get('item1')} × {p.get('item2')} на {p.get('t')} с ({ratio:.0%})")
    return out


@tool("render_graphics", "Рендер графики поверх нарезки шаблонами Remotion: караоке-субтитры, хук, плашки, счётчики. "
                          "Проверяет план до рендера, накладывает слои через ProRes 4444, проверяет перекрытие лица.",
      {"type": "object", "required": ["plan"], "properties": {
          "plan": {"type": "object", "required": ["items"],
                   "description": ("План графики. Пример: {\"style\": \"clean\", \"captions\": {\"enabled\": true, "
                                   "\"emphasis\": [\"90%\"]}, \"items\": [{\"template\": \"HookTitle\", \"startMs\": 0, "
                                   "\"durationMs\": 2200, \"props\": {\"lines\": [\"ЛЮДИ В 90%\", \"НЕ УМЕЮТ\", \"ПИСАТЬ ПРОМТЫ\"], "
                                   "\"zone\": \"top\"}}, {\"template\": \"PunchWord\", \"startMs\": 13100, \"durationMs\": 1200, "
                                   "\"props\": {\"text\": \"НЮАНСЫ\", \"style\": \"yellow\", \"zone\": \"top\"}}]}. "
                                   "Караоке (KaraokeCaptions) в items не писать — его добавляет captions.enabled."),
                   "properties": {
                       "style": {"type": "string", "enum": ["clean", "bold", "warm-film"]},
                       "captions": {"type": "object", "properties": {"enabled": {"type": "boolean"},
                                                                     "emphasis": {"type": "array", "items": {"type": "string"}}}},
                       "items": {"type": "array", "items": {"type": "object", "required": ["template", "startMs", "durationMs", "props"],
                                 "properties": {"template": {"type": "string", "enum": ["HookTitle", "PunchWord", "ListCard", "Counter", "LowerThird"]},
                                                "startMs": {"type": "integer"}, "durationMs": {"type": "integer"},
                                                "props": {"type": "object", "description": "свойства шаблона: HookTitle lines[] + zone; PunchWord text + style(yellow|dark|clean) + zone; Counter fromValue/toValue/label; ListCard title + items[]"}}}}}},
          "name": {"type": "string", "description": "имя версии: по умолчанию <latest>-gfx"}}})
async def render_graphics(args):
    # 1. Последняя версия из state
    latest = _latest()
    if not latest:
        return text_result("нет версии: сначала cut", True)
    latest_name, art = latest
    src = Path(art["path"])
    if not src.is_file() or state.sha(src) != art.get("sha"):
        return text_result("файл последней версии изменён вне студии: собери его заново инструментом cut", True)

    raw_name = args.get("name")
    if raw_name:
        name = re.sub(r"[^\w\-]", "", str(raw_name))[:24] or f"{latest_name}-gfx"
    else:
        name = f"{latest_name}-gfx"
    if name == latest_name:
        name = f"{latest_name}-gfx"

    # 2. Слова и длительность
    wf = words_for(src)
    words: list[dict] = []
    if wf and wf.is_file():
        try:
            words = json.loads(wf.read_text(encoding="utf-8")).get("words") or []
        except (OSError, ValueError):
            words = []

    try:
        info = video_info(src)
    except Exception as exc:
        return text_result(f"Не удалось получить информацию о видео: {exc}", True)

    duration_sec = info["duration"]
    duration_ms = int(round(duration_sec * 1000))

    # 3. Зоны лица: кэш или video-vision analyze
    job = config.job_dir()
    cached_candidates = [
        job / "work" / "watch" / art.get("sha", "") / "vision" / "analysis.json",
        src.parent / "vision" / "analysis.json",
        job / "work" / "probe" / "vision" / "analysis.json",
    ]
    face_zones = None
    for cand in cached_candidates:
        if cand.is_file():
            try:
                cdata = json.loads(cand.read_text(encoding="utf-8"))
                if "face_zones" in cdata:
                    face_zones = cdata["face_zones"]
                    break
            except (OSError, ValueError):
                pass

    if face_zones is None:
        vision_dir = job / "work" / name / "vision"
        vision_dir.mkdir(parents=True, exist_ok=True)
        vproc = run([
            config.VIDEO_VISION,
            "analyze",
            str(src),
            "--out", str(vision_dir),
            "--canvas", "1080x1920",
        ], timeout=600, nice=True)
        try:
            an = json.loads((vision_dir / "analysis.json").read_text(encoding="utf-8"))
            face_zones = an.get("face_zones") or []
        except (OSError, ValueError):
            return text_result(f"video-vision не смог определить зоны лица: {vproc.stderr[-300:]}", True)

    # 4. Валидация плана
    raw_plan = args.get("plan")
    if not isinstance(raw_plan, dict):
        return text_result("поле 'plan' должно быть объектом", True)

    errors, norm_plan = plan.validate_plan(
        raw_plan,
        duration_ms=duration_ms,
        words=words,
        face_zones=face_zones,
    )
    if errors:
        return text_result("Ошибки в плане графики:\n" + "\n".join(f"- {e}" for e in errors), True)

    # 5. Караоке-субтитры (по умолчанию enabled=True)
    captions_cfg = raw_plan.get("captions")
    if captions_cfg is None:
        captions_enabled = True
        emphasis = None
    elif isinstance(captions_cfg, dict):
        captions_enabled = captions_cfg.get("enabled", True)
        emphasis = captions_cfg.get("emphasis")
    else:
        captions_enabled = bool(captions_cfg)
        emphasis = None

    items = list(norm_plan.get("items") or [])
    if captions_enabled and words:
        plan_style = norm_plan.get("style", "clean")
        chunks = plan.build_caption_chunks(words, emphasis=emphasis)
        if chunks:
            cap_layers = caption_layers(chunks, style=plan_style, duration_ms=duration_ms, words=words)
            items.extend(cap_layers)

    items.sort(key=lambda x: (x.get("startMs", 0), x.get("durationMs", 0)))

    # 6. Рендер каждого слоя через render_overlay
    out_dir = job / "work" / name
    overlays_dir = out_dir / "overlays"
    overlays_dir.mkdir(parents=True, exist_ok=True)

    overlays_list: list[dict] = []
    for idx, it in enumerate(items):
        tmpl = it.get("template")
        props = dict(it.get("props") or {})
        if "durationMs" not in props:
            props["durationMs"] = it.get("durationMs", 1000)
        try:
            mov = render_overlay(tmpl, props, overlays_dir)
        except Exception as exc:
            return text_result(f"Ошибка рендера слоя #{idx + 1} ({tmpl}): {exc}", True)

        item_name = it.get("name") or tmpl
        overlays_list.append({
            "name": item_name,
            "path": str(mov),
            "startMs": int(it.get("startMs", 0)),
            "durationMs": int(props.get("durationMs", it.get("durationMs", 0))),
        })

    overlays_json_path = out_dir / "overlays.json"
    overlays_json_path.write_text(json.dumps(overlays_list, ensure_ascii=False, indent=2), encoding="utf-8")

    # 7. Композит через composite
    dst = out_dir / f"{name}.mp4"
    try:
        composite(src, overlays_list, dst)
    except Exception as exc:
        return text_result(f"Ошибка композита ffmpeg: {exc}", True)

    if wf and wf.is_file():
        (out_dir / "words.json").write_bytes(wf.read_bytes())

    # 8. Проверка перекрытия лица face_overlap
    overlap_dir = out_dir / "vision_overlap"
    try:
        fo_res = face_overlap(dst, overlays_list, overlap_dir)
    except Exception as exc:
        return text_result(f"Ошибка проверки перекрытия лица: {exc}", True)

    collisions = layer_collisions(fo_res)
    if collisions:
        dst.unlink(missing_ok=True)
        return text_result("Слои накладываются друг на друга (текст на тексте): " + "; ".join(collisions)
                           + ". Разнеси элементы по времени или по зонам и вызови render_graphics снова.", True)
    max_face_overlap = float(fo_res.get("max") or 0.0)
    if max_face_overlap > 0.05:
        dst.unlink(missing_ok=True)
        bad_items = [it for it in fo_res.get("items") or [] if float(it.get("max_face_overlap") or 0.0) > 0.05]
        details = []
        for bit in bad_items:
            pct = round(bit["max_face_overlap"] * 100, 1)
            details.append(f"слой «{bit.get('name')}» на {bit.get('max_overlap_t', 0.0):.1f} с (перекрытие {pct}%)")
        err_text = "Графика закрывает лицо (> 5%):\n" + "\n".join(f"- {d}" for d in details) + \
                   "\nПодсказка: перенеси в зону top/bottom_safe или сдвинь во времени."
        return text_result(err_text, True)

    state.register_artifact(name, dst, kind="graphics", viewed=False, items=len(overlays_list))
    state.event("render_graphics", name=name, layers=len(overlays_list), face_overlap_max=max_face_overlap)

    # 9. Возврат результата
    layers_summary = [
        {
            "name": ov["name"],
            "startMs": ov["startMs"],
            "durationMs": ov["durationMs"],
            "mov": rel(Path(ov["path"])),
        }
        for ov in overlays_list
    ]
    return json_result({
        "video": rel(dst),
        "layers": layers_summary,
        "face_overlap_max": max_face_overlap,
        "next": f'Посмотри ролик: watch(video="{rel(dst)}"). Проверь каждый текст в полном кадре.',
    })
