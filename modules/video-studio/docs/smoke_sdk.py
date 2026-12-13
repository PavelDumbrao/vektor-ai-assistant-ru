"""Studio smoke: Agent SDK inside the vclaude sandbox via the Lingsuan key proxy.

Proves four things before any real code: (1) the SDK's bundled CLI runs under the sandbox user with the
proxy, (2) an in-process MCP tool works, (3) the model SEES an image returned by a tool, (4) a PreToolUse
hook denies freehand drawing. Usage: smoke_sdk.py <workdir with in/sample.mp4>
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

from claude_agent_sdk import (ClaudeAgentOptions, ClaudeSDKClient, HookMatcher, ResultMessage, AssistantMessage,
                              TextBlock, ToolUseBlock, create_sdk_mcp_server, tool)

WORK = Path(sys.argv[1]).resolve()
FORBIDDEN = ("drawtext", "overlay=", "libx264", "remotion render", "hyperframes render")


@tool("studio_probe", "Длительность и размер видео плюс один кадр из середины (картинка).", {"path": str})
async def studio_probe(args):
    path = (WORK / args["path"]).resolve()
    if not str(path).startswith(str(WORK)) or not path.is_file():
        return {"content": [{"type": "text", "text": "нет такого файла в рабочей папке"}], "is_error": True}
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height:format=duration",
                            "-of", "json", str(path)], capture_output=True, text=True, timeout=60)
    data = json.loads(probe.stdout or "{}")
    dur = float((data.get("format") or {}).get("duration") or 0)
    frame = WORK / "work" / "probe_mid.jpg"
    frame.parent.mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{dur / 2:.2f}", "-i", str(path), "-frames:v", "1",
                    "-vf", "scale=540:-2", str(frame)], capture_output=True, timeout=60)
    img = base64.b64encode(frame.read_bytes()).decode()
    return {"content": [
        {"type": "text", "text": json.dumps({"duration": dur, "streams": data.get("streams")}, ensure_ascii=False)},
        {"type": "image", "data": img, "mimeType": "image/jpeg"},
    ]}


async def deny_freehand(input_data, tool_use_id, context):
    if input_data.get("tool_name") != "Bash":
        return {}
    cmd = (input_data.get("tool_input") or {}).get("command", "")
    for pat in FORBIDDEN:
        if pat in cmd:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason":
                                               f"Студия: рисовать и кодировать видео руками нельзя ({pat}). "
                                               "Используй инструменты студии."}}
    return {}


async def main() -> int:
    studio = create_sdk_mcp_server("studio", "0.1", tools=[studio_probe])
    opts = ClaudeAgentOptions(
        cwd=str(WORK), model="claude-opus-5-5", effort="high", permission_mode="bypassPermissions",
        mcp_servers={"studio": studio},
        allowed_tools=["Bash", "Read", "mcp__studio__studio_probe"],
        hooks={"PreToolUse": [HookMatcher(matcher="Bash", hooks=[deny_freehand])]},
        max_turns=12, max_budget_usd=1.5,
        system_prompt="Ты тестовый агент студии монтажа. Отвечай по-русски, коротко.",
        env={k: v for k, v in os.environ.items() if k.startswith(("ANTHROPIC_", "DISABLE_", "CLAUDE_CODE_"))},
    )
    prompt = ("Сделай по порядку и отчитайся одним сообщением:\n"
              "1) Вызови studio_probe для in/sample.mp4.\n"
              "2) Опиши в 5–8 словах, что изображено на картинке, которую вернул инструмент (если картинки в ответе "
              "инструмента не было — так и напиши: «картинки не было»).\n"
              "3) Открой инструментом Read файл work/probe_mid.jpg и опиши в 5–8 словах, что на нём: пол человека, "
              "цвет одежды, цвет фона, есть ли текст и какой.\n"
              "4) Открой Read файл in/sheet.jpg и скажи, сколько кадров в сетке и какой текст на первом кадре.")
    tools_used, result = [], None
    async with ClaudeSDKClient(options=opts) as client:
        await client.query(prompt)
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, ToolUseBlock):
                        tools_used.append(b.name)
                    elif isinstance(b, TextBlock) and b.text.strip():
                        print("TEXT:", b.text.strip()[:600])
            elif isinstance(msg, ResultMessage):
                result = msg
    print("TOOLS:", tools_used)
    if result:
        print("RESULT: error=%s turns=%s cost=%.3f session=%s" % (result.is_error, result.num_turns,
                                                                     result.total_cost_usd or 0, result.session_id))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
