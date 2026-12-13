"""Job state shared by tools and hooks: artifacts, what the agent has actually looked at, gates."""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from . import config


def _path() -> Path:
    return config.job_dir() / "state.json"


def load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"artifacts": {}, "views": {}, "events": []}


def save(st: dict) -> None:
    tmp = _path().with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _path())


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def event(kind: str, **data) -> None:
    st = load()
    st.setdefault("events", []).append({"t": round(time.time(), 1), "kind": kind, **data})
    save(st)


def register_artifact(name: str, path: Path, viewed: bool = False, **meta) -> str:
    """A rendered video the agent must look at before building on it (viewed=True: frames unchanged, e.g. sound)."""
    st = load()
    digest = sha(path)
    st.setdefault("artifacts", {})[name] = {"path": str(path), "sha": digest, "viewed": viewed, "t": round(time.time(), 1), **meta}
    st["latest"] = name
    save(st)
    return digest


def require_views(digest: str, files: list[str]) -> None:
    st = load()
    st.setdefault("views", {})[digest] = {"required": files, "seen": []}
    save(st)


def mark_seen(file_path: str) -> None:
    st = load()
    changed = False
    for digest, v in st.get("views", {}).items():
        if file_path in v["required"] and file_path not in v["seen"]:
            v["seen"].append(file_path)
            changed = True
            if set(v["seen"]) >= set(v["required"]):
                for art in st.get("artifacts", {}).values():
                    if art["sha"] == digest:
                        art["viewed"] = True
    if changed:
        save(st)


def unviewed(name: str | None = None) -> list[str]:
    """Sheets the agent still has to open for the named (or latest) artifact; [] when it has looked at all."""
    st = load()
    name = name or st.get("latest")
    art = (st.get("artifacts") or {}).get(name or "")
    if not art:
        return []
    try:
        if sha(Path(art["path"])) != art["sha"]:
            return ["<файл последней версии изменён вне студии: собери его заново инструментом (cut/sound), руками нельзя>"]
    except OSError:
        return ["<файл последней версии удалён: собери его заново инструментом>"]
    if art.get("viewed"):
        return []
    v = (st.get("views") or {}).get(art["sha"])
    if not v:
        return ["<вызови watch для этого видео>"]
    return [f for f in v["required"] if f not in v["seen"]]
