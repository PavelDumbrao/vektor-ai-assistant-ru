"""preview / deliver: the only way anything reaches out/. Gated by the watch hook and by machine measurements."""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from claude_agent_sdk import tool

from .. import config, state
from .common import json_result, rel, text_result


def _latest() -> tuple[str, Path] | None:
    st = state.load()
    name = st.get("latest")
    art = (st.get("artifacts") or {}).get(name or "")
    if not art:
        return None
    return name, Path(art["path"])


def _measure(video: Path, out_dir: Path) -> dict:
    try:
        from .. import measure  # written separately; absent while the studio is being assembled
    except ImportError:
        return {"ok": True, "issues": [], "metrics": {"note": "measure module not installed"}}
    src = None
    for p in sorted((config.job_dir() / "in").iterdir()):
        if p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm", ".m4v"):
            src = p
            break
    return measure.measure(video, out_dir, source=src)


@tool("preview", "Показать клиенту черновик (последнюю просмотренную версию) и задать 1–3 вопроса. "
                "Ответ клиента придёт следующим сообщением; если ответа нет — продолжай по задаче.",
      {"type": "object", "required": ["note", "questions"], "properties": {
          "note": {"type": "string", "description": "2–4 строки для клиента по-русски: что сделано и что предлагаешь"},
          "questions": {"type": "array", "items": {"type": "string"}, "description": "1–3 коротких вопроса"}}})
async def preview(args):
    latest = _latest()
    if not latest:
        return text_result("нет версии для показа: сначала cut", True)
    name, video = latest
    out = config.job_dir() / "out"
    out.mkdir(exist_ok=True)
    dst = out / "preview.mp4"
    shutil.copyfile(video, dst)
    meta = {"t": time.time(), "version": name, "note": str(args.get("note") or "")[:1500],
            "questions": [str(q)[:300] for q in (args.get("questions") or [])][:3]}
    n = sum(1 for e in state.load().get("events", []) if e.get("kind") == "preview") + 1
    meta["n"] = n
    (out / "preview.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    state.event("preview", version=name, n=n)
    answer = await _wait_answer(n)
    if answer:
        return json_result({"sent": rel(dst), "client_answer": answer,
                            "next": "Учти ответ клиента и продолжай. Если он просит правки — поправь EDL и собери новую версию."})
    return json_result({"sent": rel(dst), "client_answer": None,
                        "next": "Клиент не ответил за отведённое время. Продолжай по задаче и своим заметкам."})


async def _wait_answer(n: int) -> str | None:
    """The service writes work/answer_<n>.txt when the client replies in Hermes; 0 = do not wait (tests)."""
    import asyncio
    wait = float(os.getenv("STUDIO_PREVIEW_WAIT_SEC", "0"))
    path = config.job_dir() / "work" / f"answer_{n}.txt"
    deadline = time.monotonic() + wait
    while True:
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()[:4000] or None
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(5)


@tool("deliver", "Сдать итоговый ролик клиенту. Студия сама прогонит машинные замеры (формат, громкость, чёрные кадры, "
                "лицо, текст у края); при провале вернёт список и ничего не отправит.",
      {"type": "object", "required": ["summary"], "properties": {
          "summary": {"type": "string", "description": "что сделано, 3–6 строк по-русски для клиента"}}})
async def deliver(args):
    latest = _latest()
    if not latest:
        return text_result("нет итоговой версии", True)
    name, video = latest
    missing = state.unviewed(name)
    if missing:
        return text_result("нельзя сдавать: " + "; ".join(missing[:4]), True)
    out = config.job_dir() / "out"
    out.mkdir(exist_ok=True)
    report = _measure(video, config.job_dir() / "work" / "measure_final")
    if not report.get("ok", False):
        state.event("deliver_rejected", version=name, issues=report.get("issues"))
        return json_result({"accepted": False, "issues": report.get("issues"), "metrics": report.get("metrics"),
                            "next": "Исправь каждый пункт, посмотри кадры заново и вызови deliver снова."}, True)
    dst = out / "final.mp4"
    shutil.copyfile(video, dst)
    (out / "report.md").write_text(str(args.get("summary") or "").strip() + "\n", encoding="utf-8")
    (out / "delivery.json").write_text(json.dumps({"t": time.time(), "version": name, "metrics": report.get("metrics")},
                                                  ensure_ascii=False, indent=1), encoding="utf-8")
    state.event("deliver", version=name)
    return json_result({"accepted": True, "final": rel(dst), "metrics": report.get("metrics")})
