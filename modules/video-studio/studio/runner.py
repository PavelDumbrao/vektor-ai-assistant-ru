"""Run one studio job: python -m studio.runner <job_dir> [--resume SESSION] [--message TEXT]

Job dir layout: TASK.md, in/ (sources), work/ (everything the agent makes), out/ (preview/final only), state.json.
Runs inside the vclaude sandbox with ANTHROPIC_* pointing at the key proxy. Writes log.jsonl and result.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher, ResultMessage,
                              TextBlock, ToolUseBlock)

from . import config, hooks
from .tools.server import build_server, tool_names

METHOD = (Path(__file__).parent / "prompts" / "METHOD.md").read_text(encoding="utf-8")


def _options(job: Path, resume: str | None) -> ClaudeAgentOptions:
    env = {k: v for k, v in os.environ.items() if k.startswith(("ANTHROPIC_", "DISABLE_", "CLAUDE_CODE_", "HYPERFRAMES_", "WHISPER_"))}
    return ClaudeAgentOptions(
        cwd=str(job), model=config.MODEL, effort=config.EFFORT, permission_mode="bypassPermissions",
        mcp_servers={"studio": build_server()},
        allowed_tools=["Read", "Write", "Edit", "Bash", "Glob", "Grep", *tool_names()],
        disallowed_tools=["WebFetch", "WebSearch", "Task", "NotebookEdit"],
        hooks={
            "PreToolUse": [HookMatcher(matcher="Bash", hooks=[hooks.pre_tool_use]),
                           HookMatcher(matcher="|".join(sorted(hooks.GATED_TOOLS)), hooks=[hooks.pre_tool_use])],
            "PostToolUse": [HookMatcher(matcher="Read", hooks=[hooks.post_tool_use])],
        },
        system_prompt=METHOD + "\n\n## Задание\n" + (job / "TASK.md").read_text(encoding="utf-8"),
        max_turns=config.MAX_TURNS, max_budget_usd=config.MAX_BUDGET_USD, resume=resume, env=env,
    )


async def run(job: Path, prompt: str, resume: str | None) -> dict:
    os.environ["STUDIO_JOB"] = str(job)
    for d in ("work", "out"):
        (job / d).mkdir(exist_ok=True)
    log = open(job / "log.jsonl", "a", encoding="utf-8")
    started = time.time()
    tools_used: list[str] = []
    result: ResultMessage | None = None
    async with ClaudeSDKClient(options=_options(job, resume)) as client:
        await client.query(prompt)
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, ToolUseBlock):
                        tools_used.append(b.name)
                        log.write(json.dumps({"t": round(time.time() - started), "tool": b.name, "input": str(b.input)[:400]}, ensure_ascii=False) + "\n")
                    elif isinstance(b, TextBlock) and b.text.strip():
                        log.write(json.dumps({"t": round(time.time() - started), "text": b.text.strip()[:1500]}, ensure_ascii=False) + "\n")
                log.flush()
            elif isinstance(msg, ResultMessage):
                result = msg
    log.close()
    out = {"session_id": result.session_id if result else None, "is_error": bool(result and result.is_error),
           "turns": result.num_turns if result else None, "cost_usd": round((result.total_cost_usd or 0) if result else 0, 4),
           "seconds": round(time.time() - started), "tools": tools_used,
           "final_text": (result.result if result else "")[:3000] if result else ""}
    (job / "result.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("job")
    ap.add_argument("--resume")
    ap.add_argument("--message", help="follow-up for a resumed session (client answer); default: TASK.md")
    a = ap.parse_args()
    job = Path(a.job).resolve()
    prompt = a.message or ("Начинай работу по заданию. Исходники в in/. Сначала probe, потом watch исходника.")
    out = asyncio.run(run(job, prompt, a.resume))
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 1 if out["is_error"] else 0


if __name__ == "__main__":
    sys.exit(main())
