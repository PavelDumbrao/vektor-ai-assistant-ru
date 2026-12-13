#!/usr/bin/env python3
"""Derive `iq1` releases (Instant Queue-less Telegram Intake + certifi 2026.10.19)
from the 3 active live parents on Hostinger VPS (run as root).

Fixes all timing windows where a follow-up Telegram message sent right after
setting a task fell into the next-turn queue instead of being accepted immediately:
1. Pre-agent / `_AGENT_PENDING_SENTINEL` window (0..4s after task start):
   stashes text/voice/document follow-ups into `_pre_agent_steers` and merges
   them directly into the initial `run_conversation` prompt (plus `track_agent`
   handoff for the 25ms promotion race).
2. Active LLM call window: `busy_input_mode=steer` uses `redirect_or_steer()`,
   immediately aborting ONLY the stale in-flight LLM stream (`redirect_abort`)
   and retrying with the follow-up appended, while degrading safely to `steer()`
   during tool execution so running tools/subagents are never killed.
3. Between-step & finalization windows: `_conversation_loop_active` mutex gate
   accepts between-step follow-ups into `_pending_redirect`, folds tool-less
   `_pre_api_steer` before API calls, and drains late follow-ups before exiting
   `run_conversation` on a non-tool response.
4. Removes the 3.0s `HERMES_TELEGRAM_FOLLOWUP_GRACE_SECONDS` queue bypass in
   `steer` mode, folds document/audio/video attachment context notes into
   `_prepare_busy_steer_text`, re-anchors replies to the follow-up message
   (backported from Hermes v1.0.2 #115001), and suppresses English queue/redirect
   ack spam when `busy_steer_ack_enabled` is false.
5. Upgrades `certifi` in the release venv to `2026.10.19` (post-eMudhra distrust,
   matching Hermes v1.0.2 security pin).

Usage: build_instant_intake_iq1.py [--dry-run]
"""
from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path("/opt/vektor")
UP = ROOT / "admin/upgrades/v0.21.0"
UV = ROOT / "tools/uv-0.12.3/uv"

PARENTS = [
    "hermes-0.21.0-29112bef-vektor3-pavel-tglf2-vtm1-tgrel8-pmfix2-pi2-lm2-tgvid1-kb2",
    "hermes-0.21.0-29112bef-vektor3-vyacheslav-tglf1-vtm1-tgrel2-pmfix2-pi2-li2-lm2-tgvid1k2",
    "hermes-0.21.0-29112bef-vektor4-modern-tglf1-vtm1-tgrel2-pmfix2-pi2-li2-groupss3-lm2-tk2",
]

RA = "run_agent.py"
CL = "agent/conversation_loop.py"
GW = "gateway/run.py"

PATCHES: dict[str, list[tuple[str, str]]] = {
    RA: [
        (
            '        _abort_active_request = getattr(self, "_active_request_abort", None)\n'
            '        if callable(_abort_active_request):\n'
            '            try:\n'
            '                _abort_active_request("redirect_abort")\n'
            '            except Exception:\n'
            '                logger.debug("Failed to abort request for redirect", exc_info=True)\n'
            '        return True\n\n'
            '    def _has_pending_redirect(self) -> bool:\n',
            '        _abort_active_request = getattr(self, "_active_request_abort", None)\n'
            '        if callable(_abort_active_request):\n'
            '            try:\n'
            '                _abort_active_request("redirect_abort")\n'
            '            except Exception:\n'
            '                logger.debug("Failed to abort request for redirect", exc_info=True)\n'
            '        return True\n\n'
            '    def redirect_or_steer(self, text: str) -> bool:\n'
            '        """Accept a user follow-up immediately at any stage of a live turn.\n\n'
            '        1. During an in-flight LLM request -> ``redirect()`` cancels only that\n'
            '           request and immediately retries with the follow-up appended.\n'
            '        2. During tool execution -> ``redirect()`` delegates to ``steer()`` so\n'
            '           in-flight tools finish safely and see the message right after.\n'
            '        3. In the turn prologue or between iterations (neither tool nor model\n'
            '           request flag active yet, while ``_conversation_loop_active`` holds)\n'
            '           -> stashes into ``_pending_redirect`` without setting interrupt so\n'
            '           the top-of-loop / pre-exit drain picks it up immediately.\n'
            '        """\n'
            '        if not text or not text.strip():\n'
            '            return False\n'
            '        cleaned = text.strip()\n'
            '        if self.redirect(cleaned):\n'
            '            return True\n'
            '        if getattr(self, "_executing_tools", False):\n'
            '            return self.steer(cleaned)\n'
            '        _redirect_lock = getattr(self, "_pending_redirect_lock", None)\n'
            '        if _redirect_lock is not None:\n'
            '            with _redirect_lock:\n'
            '                if not getattr(self, "_conversation_loop_active", False):\n'
            '                    return False\n'
            '                if self._interrupt_requested and not self._pending_redirect:\n'
            '                    return False\n'
            '                if self._pending_redirect:\n'
            '                    self._pending_redirect = (\n'
            '                        f"{self._pending_redirect}\\n\\n"\n'
            '                        f"[Additional user correction]\\n{cleaned}"\n'
            '                    )\n'
            '                else:\n'
            '                    self._pending_redirect = cleaned\n'
            '                return True\n'
            '        if not getattr(self, "_conversation_loop_active", False):\n'
            '            return False\n'
            '        existing = getattr(self, "_pending_redirect", None)\n'
            '        if getattr(self, "_interrupt_requested", False) and not existing:\n'
            '            return False\n'
            '        self._pending_redirect = (\n'
            '            f"{existing}\\n\\n[Additional user correction]\\n{cleaned}"\n'
            '            if existing\n'
            '            else cleaned\n'
            '        )\n'
            '        return True\n\n'
            '    def _has_pending_redirect(self) -> bool:\n',
        ),
        (
            '            with bind_subagent_parent(self), scoped_runtime_main({}):\n'
            '                try:\n'
            '                    if durable_turn_lease_thread is not None:\n',
            '            with bind_subagent_parent(self), scoped_runtime_main({}):\n'
            '                self._conversation_loop_active = True\n'
            '                try:\n'
            '                    if durable_turn_lease_thread is not None:\n',
        ),
        (
            '                finally:\n'
            '                    # The lease remains held through relay/task finalization, but\n'
            '                    # those post-loop steps must not receive a late refresh\n'
            '                    # interrupt that poisons the next turn on a cached agent.\n'
            '                    _stop_durable_turn_lease_refresher()\n',
            '                finally:\n'
            '                    self._conversation_loop_active = False\n'
            '                    # The lease remains held through relay/task finalization, but\n'
            '                    # those post-loop steps must not receive a late refresh\n'
            '                    # interrupt that poisons the next turn on a cached agent.\n'
            '                    _stop_durable_turn_lease_refresher()\n',
        ),
    ],
    CL: [
        (
            '    while (api_call_count < agent.max_iterations and agent.iteration_budget.remaining > 0) or agent._budget_grace_call:\n'
            '        _redirect_text = agent._drain_pending_redirect()\n',
            '    agent._conversation_loop_active = True\n'
            '    while (api_call_count < agent.max_iterations and agent.iteration_budget.remaining > 0) or agent._budget_grace_call:\n'
            '        _redirect_text = agent._drain_pending_redirect()\n',
        ),
        (
            '            if not _injected:\n'
            '                # No tool message to inject into — put it back so\n'
            '                # the post-tool-execution drain picks it up later.\n'
            '                _lock = getattr(agent, "_pending_steer_lock", None)\n'
            '                if _lock is not None:\n'
            '                    with _lock:\n'
            '                        if agent._pending_steer:\n'
            '                            agent._pending_steer = agent._pending_steer + "\\n" + _pre_api_steer\n'
            '                        else:\n'
            '                            agent._pending_steer = _pre_api_steer\n'
            '                else:\n'
            '                    existing = getattr(agent, "_pending_steer", None)\n'
            '                    agent._pending_steer = (existing + "\\n" + _pre_api_steer) if existing else _pre_api_steer\n',
            '            if not _injected:\n'
            '                # No prior tool message yet (e.g. turn prologue steer before\n'
            '                # any tool call): apply immediately as a user turn addition\n'
            '                # so a non-tool response still sees and answers it.\n'
            '                _apply_active_turn_redirect(agent, messages, _pre_api_steer)\n'
            '                if isinstance(original_user_message, str):\n'
            '                    original_user_message = (\n'
            '                        f"{original_user_message}\\n\\n"\n'
            '                        f"User correction during the turn: {_pre_api_steer}"\n'
            '                    )\n'
            '                agent._persist_session(messages, conversation_history)\n',
        ),
        (
            '                append_message(messages, final_msg)\n'
            '                # Make the completed answer durable before leaving the loop —\n',
            '                _late_followup = None\n'
            '                _exit_redirect_lock = getattr(agent, "_pending_redirect_lock", None)\n'
            '                if _exit_redirect_lock is not None:\n'
            '                    with _exit_redirect_lock:\n'
            '                        _late_followup = getattr(agent, "_pending_redirect", None)\n'
            '                        agent._pending_redirect = None\n'
            '                        if not _late_followup:\n'
            '                            _late_followup = agent._drain_pending_steer()\n'
            '                        if not _late_followup:\n'
            '                            agent._conversation_loop_active = False\n'
            '                else:\n'
            '                    _late_followup = agent._drain_pending_redirect() or agent._drain_pending_steer()\n'
            '                    if not _late_followup:\n'
            '                        agent._conversation_loop_active = False\n'
            '                if _late_followup:\n'
            '                    logger.info("Draining late mid-turn follow-up before final exit — continuing turn")\n'
            '                    append_message(messages, final_msg)\n'
            '                    append_message(messages, {"role": "user", "content": _late_followup})\n'
            '                    if isinstance(original_user_message, str):\n'
            '                        original_user_message = (\n'
            '                            f"{original_user_message}\\n\\n"\n'
            '                            f"User correction during the turn: {_late_followup}"\n'
            '                        )\n'
            '                    agent._session_messages = messages\n'
            '                    agent._persist_session(messages, conversation_history)\n'
            '                    final_response = None\n'
            '                    continue\n\n'
            '                append_message(messages, final_msg)\n'
            '                # Make the completed answer durable before leaving the loop —\n',
        ),
        (
            '    return finalize_turn(\n',
            '    agent._conversation_loop_active = False\n'
            '    return finalize_turn(\n',
        ),
    ],
    GW: [
        (
            '        try:\n'
            '            # If _prepare_inbound_message_text buffered image paths for native\n'
            '            # attachment, wrap the user turn as an OpenAI-style multimodal\n'
            '            # content list. Consume-and-clear so subsequent turns on the same\n'
            '            # runner instance don\'t re-attach stale images.\n'
            '            _native_imgs = self._runner._consume_pending_native_image_paths(ctx.session_key)\n',
            '        try:\n'
            '            _early_steers = self._runner._pop_pre_agent_steers(ctx.session_key)\n'
            '            if _early_steers:\n'
            '                _early_joined = "\\n\\n".join(s for s in _early_steers if s)\n'
            '                if _early_joined:\n'
            '                    logger.info(\n'
            '                        "Merged %d pre-agent follow-up message(s) into initial turn for %s",\n'
            '                        len(_early_steers), ctx.session_key,\n'
            '                    )\n'
            '                    ctx.message = f"{ctx.message}\\n\\n{_early_joined}" if ctx.message else _early_joined\n'
            '                    if isinstance(_persist_user_message_override, str):\n'
            '                        _persist_user_message_override = (\n'
            '                            f"{_persist_user_message_override}\\n\\n{_early_joined}"\n'
            '                            if _persist_user_message_override\n'
            '                            else _early_joined\n'
            '                        )\n'
            '            # If _prepare_inbound_message_text buffered image paths for native\n'
            '            # attachment, wrap the user turn as an OpenAI-style multimodal\n'
            '            # content list. Consume-and-clear so subsequent turns on the same\n'
            '            # runner instance don\'t re-attach stale images.\n'
            '            _native_imgs = self._runner._consume_pending_native_image_paths(ctx.session_key)\n',
        ),
        (
            '        self._busy_input_modes_by_profile: Dict[str, str] = {}\n'
            '        self._busy_text_modes_by_profile: Dict[str, str] = {}\n',
            '        self._busy_input_modes_by_profile: Dict[str, str] = {}\n'
            '        self._busy_text_modes_by_profile: Dict[str, str] = {}\n'
            '        self._pre_agent_steers: Dict[str, List[str]] = {}\n'
            '        self._pre_agent_steers_lock = threading.Lock()\n',
        ),
        (
            '    async def _prepare_busy_steer_text(self, event: MessageEvent) -> str:\n'
            '        """Return steerable text for a busy follow-up, transcribing voice first.\n',
            '    def _stash_pre_agent_steer(self, session_key: Optional[str], text: str) -> bool:\n'
            '        """Stash a follow-up that arrived while the session agent is still initializing."""\n'
            '        cleaned = (text or "").strip()\n'
            '        if not session_key or not cleaned:\n'
            '            return False\n'
            '        lock = getattr(self, "_pre_agent_steers_lock", None)\n'
            '        store = self.__dict__.setdefault("_pre_agent_steers", {})\n'
            '        if lock is not None:\n'
            '            with lock:\n'
            '                store.setdefault(session_key, []).append(cleaned)\n'
            '        else:\n'
            '            store.setdefault(session_key, []).append(cleaned)\n'
            '        return True\n\n'
            '    def _pop_pre_agent_steers(self, session_key: Optional[str]) -> List[str]:\n'
            '        """Pop and return all pre-agent follow-ups stashed for *session_key*."""\n'
            '        if not session_key:\n'
            '            return []\n'
            '        store = getattr(self, "_pre_agent_steers", None)\n'
            '        if not store:\n'
            '            return []\n'
            '        lock = getattr(self, "_pre_agent_steers_lock", None)\n'
            '        if lock is not None:\n'
            '            with lock:\n'
            '                return list(store.pop(session_key, ()) or ())\n'
            '        return list(store.pop(session_key, ()) or ())\n\n'
            '    def _reanchor_running_turn_event(self, session_key: Optional[str], event: MessageEvent) -> None:\n'
            '        """Re-anchor the active turn reply target onto the latest merged follow-up (#115001)."""\n'
            '        if not session_key:\n'
            '            return\n'
            '        state = self._peek_session_state(session_key)\n'
            '        turn = getattr(state, "turn", None) if state is not None else None\n'
            '        if turn is None:\n'
            '            return\n'
            '        anchor = self._reply_anchor_for_event(event)\n'
            '        inbound_id = str(event.message_id) if getattr(event, "message_id", None) else None\n'
            '        turn_event = getattr(turn, "event", None)\n'
            '        if turn_event is not None and turn_event is not event:\n'
            '            turn_event.reply_anchor_override = anchor\n'
            '            if inbound_id:\n'
            '                turn_event.ledger_message_id = inbound_id\n'
            '        turn_ctx = getattr(turn, "ctx", None)\n'
            '        if turn_ctx is not None:\n'
            '            turn_ctx.event_message_id = anchor\n'
            '            if inbound_id:\n'
            '                turn_ctx.inbound_message_id = inbound_id\n\n'
            '    async def _prepare_busy_steer_text(self, event: MessageEvent) -> str:\n'
            '        """Return steerable text for a busy follow-up, transcribing voice first.\n',
        ),
        (
            '        text = (event.text or "").strip()\n'
            '        if not self._pending_event_audio_paths(event):\n'
            '            return text\n\n'
            '        adapter = self._adapter_for_source(event.source)\n'
            '        enriched_text, successful_transcripts = await self._transcribe_and_echo_pending_voice(\n'
            '            event,\n'
            '            adapter,\n'
            '            event.source,\n'
            '            text,\n'
            '            log_context="Busy-steer",\n'
            '        )\n'
            '        if not successful_transcripts:\n'
            '            return text\n'
            '        return (enriched_text or text).strip()\n',
            '        text = (event.text or "").strip()\n'
            '        voice_paths = set(self._pending_event_audio_paths(event) or ())\n'
            '        if voice_paths:\n'
            '            adapter = self._adapter_for_source(event.source)\n'
            '            enriched_text, successful_transcripts = await self._transcribe_and_echo_pending_voice(\n'
            '                event,\n'
            '                adapter,\n'
            '                event.source,\n'
            '                text,\n'
            '                log_context="Busy-steer",\n'
            '            )\n'
            '            if successful_transcripts:\n'
            '                text = (enriched_text or text).strip()\n'
            '        media_urls = getattr(event, "media_urls", None) or []\n'
            '        if media_urls:\n'
            '            import mimetypes as _mimetypes\n'
            '            from tools.credential_files import to_agent_visible_cache_path as _to_agent_path\n'
            '            notes: List[str] = []\n'
            '            for idx, path in enumerate(media_urls):\n'
            '                if not path or path in voice_paths or _event_media_is_image(event, idx):\n'
            '                    continue\n'
            '                basename = os.path.basename(path)\n'
            '                parts = basename.split("_", 2)\n'
            '                display_name = re.sub(r"[^\\w.\\- ]", "_", parts[2] if len(parts) >= 3 else basename)\n'
            '                agent_path = _to_agent_path(path)\n'
            '                if _event_media_is_video(event, idx):\n'
            '                    notes.append(\n'
            '                        f"[The user sent a video attachment: \'{display_name}\'. "\n'
            '                        f"It is saved at: {agent_path}. Use transcription or video analysis tools if needed.]"\n'
            '                    )\n'
            '                elif _event_media_is_audio(event, idx):\n'
            '                    notes.append(\n'
            '                        f"[The user sent an audio file attachment: \'{display_name}\'. "\n'
            '                        f"It is saved at: {agent_path}. Use the transcription tool if speech analysis is needed.]"\n'
            '                    )\n'
            '                else:\n'
            '                    mtype = (\n'
            '                        event.media_types[idx]\n'
            '                        if idx < len(getattr(event, "media_types", None) or ())\n'
            '                        else ""\n'
            '                    ) or (_mimetypes.guess_type(path)[0] or "application/octet-stream")\n'
            '                    notes.append(\n'
            '                        _build_document_context_note(\n'
            '                            display_name, agent_path, mtype, content_inlined=False\n'
            '                        )\n'
            '                    )\n'
            '            if notes:\n'
            '                notes_block = "\\n\\n".join(notes)\n'
            '                text = f"{notes_block}\\n\\n{text}".strip() if text else notes_block\n'
            '        return text\n',
        ),
        (
            '        steered = False\n'
            '        redirected = False\n'
            '        if effective_mode == "steer":\n'
            '            steer_text = await self._prepare_busy_steer_text(event)\n'
            '            # A follow-up qualifies for steering when it is plain text, OR\n'
            '            # when every attachment is STT-eligible voice media whose\n'
            '            # transcript was just folded into steer_text — otherwise a voice\n'
            '            # note in steer mode silently degrades to queue mode (#58780).\n'
            '            _steer_media_urls = getattr(event, "media_urls", None) or []\n'
            '            _steer_all_voice = bool(_steer_media_urls) and (\n'
            '                len(self._pending_event_audio_paths(event)) == len(_steer_media_urls)\n'
            '            )\n'
            '            can_steer = (\n'
            '                steer_text\n'
            '                and (\n'
            '                    (\n'
            '                        event.message_type == MessageType.TEXT\n'
            '                        and not event.media_urls\n'
            '                        and not event.media_types\n'
            '                    )\n'
            '                    or _steer_all_voice\n'
            '                )\n'
            '                and running_agent is not None\n'
            '                and running_agent is not _AGENT_PENDING_SENTINEL\n'
            '                and hasattr(running_agent, "steer")\n'
            '            )\n'
            '            if can_steer:\n'
            '                try:\n'
            '                    steered = bool(running_agent.steer(steer_text))\n'
            '                except Exception as exc:\n'
            '                    logger.warning("Gateway steer failed for session %s: %s", session_key, exc)\n'
            '                    steered = False\n'
            '            if not steered:\n'
            '                # Fall back to queue (merge into pending messages, no interrupt)\n'
            '                effective_mode = "queue"\n',
            '        _configured_busy_mode = effective_mode\n'
            '        steered = False\n'
            '        redirected = False\n'
            '        if effective_mode == "steer":\n'
            '            steer_text = await self._prepare_busy_steer_text(event)\n'
            '            _steer_media_urls = getattr(event, "media_urls", None) or []\n'
            '            _has_image_media = (\n'
            '                event.message_type == MessageType.PHOTO\n'
            '                or any(_event_media_is_image(event, idx) for idx in range(len(_steer_media_urls)))\n'
            '            )\n'
            '            if steer_text and not _has_image_media:\n'
            '                if running_agent is None or running_agent is _AGENT_PENDING_SENTINEL:\n'
            '                    steered = self._stash_pre_agent_steer(session_key, steer_text)\n'
            '                    if steered:\n'
            '                        self._reanchor_running_turn_event(session_key, event)\n'
            '                        logger.info("Stashed pre-agent follow-up for starting session %s", session_key)\n'
            '                elif hasattr(running_agent, "redirect_or_steer") and getattr(running_agent, "_supports_active_turn_redirect", False) is True:\n'
            '                    try:\n'
            '                        steered = bool(running_agent.redirect_or_steer(steer_text))\n'
            '                    except Exception as exc:\n'
            '                        logger.warning("Gateway redirect_or_steer failed for session %s: %s", session_key, exc)\n'
            '                        steered = False\n'
            '                    if steered:\n'
            '                        self._reanchor_running_turn_event(session_key, event)\n'
            '                elif hasattr(running_agent, "steer"):\n'
            '                    try:\n'
            '                        steered = bool(running_agent.steer(steer_text))\n'
            '                    except Exception as exc:\n'
            '                        logger.warning("Gateway steer failed for session %s: %s", session_key, exc)\n'
            '                        steered = False\n'
            '                    if steered:\n'
            '                        self._reanchor_running_turn_event(session_key, event)\n'
            '            if not steered:\n'
            '                # Fall back to queue (merge into pending messages, no interrupt)\n'
            '                effective_mode = "queue"\n',
        ),
        (
            '        if is_steer_mode:\n'
            '            steer_ack_env = os.environ.get("HERMES_GATEWAY_BUSY_STEER_ACK_ENABLED")\n',
            '        if is_steer_mode or _configured_busy_mode == "steer":\n'
            '            steer_ack_env = os.environ.get("HERMES_GATEWAY_BUSY_STEER_ACK_ENABLED")\n',
        ),
        (
            '            if (\n'
            '                source.platform == Platform.TELEGRAM\n'
            '                and event.message_type == MessageType.TEXT\n'
            '                and _telegram_followup_grace > 0\n'
            '                and _started_at\n'
            '                and (time.time() - _started_at) <= _telegram_followup_grace\n'
            '            ):\n',
            '            if (\n'
            '                source.platform == Platform.TELEGRAM\n'
            '                and effective_busy_input_mode != "steer"\n'
            '                and event.message_type == MessageType.TEXT\n'
            '                and _telegram_followup_grace > 0\n'
            '                and _started_at\n'
            '                and (time.time() - _started_at) <= _telegram_followup_grace\n'
            '            ):\n',
        ),
        (
            '            if running_agent is _AGENT_PENDING_SENTINEL:\n'
            '                # Agent is being set up but not ready yet.\n'
            '                if event.get_command() == "stop":\n'
            '                    # Force-clean the sentinel so the session is unlocked.\n'
            '                    self._release_running_agent_state(_quick_key)\n'
            '                    logger.info("HARD STOP (pending) for session %s — sentinel cleared", _quick_key)\n'
            '                    return EphemeralReply("⚡ Force-stopped. The agent was still starting — session unlocked.")\n'
            '                # Queue the message so it will be picked up after the\n'
            '                # agent starts.\n'
            '                adapter = self._adapter_for_source(source)\n'
            '                if adapter:\n'
            '                    merge_pending_message_event(\n'
            '                        adapter._pending_messages,\n'
            '                        _quick_key,\n'
            '                        event,\n'
            '                        merge_text=True,\n'
            '                    )\n'
            '                return None\n',
            '            if running_agent is _AGENT_PENDING_SENTINEL:\n'
            '                # Agent is being set up but not ready yet.\n'
            '                if event.get_command() == "stop":\n'
            '                    # Force-clean the sentinel so the session is unlocked.\n'
            '                    self._release_running_agent_state(_quick_key)\n'
            '                    logger.info("HARD STOP (pending) for session %s — sentinel cleared", _quick_key)\n'
            '                    return EphemeralReply("⚡ Force-stopped. The agent was still starting — session unlocked.")\n'
            '                if effective_busy_input_mode == "steer":\n'
            '                    _pre_urls = getattr(event, "media_urls", None) or []\n'
            '                    _pre_img = (\n'
            '                        event.message_type == MessageType.PHOTO\n'
            '                        or any(_event_media_is_image(event, idx) for idx in range(len(_pre_urls)))\n'
            '                    )\n'
            '                    if not _pre_img:\n'
            '                        _pre_text = await self._prepare_busy_steer_text(event)\n'
            '                        if _pre_text and self._stash_pre_agent_steer(_quick_key, _pre_text):\n'
            '                            self._reanchor_running_turn_event(_quick_key, event)\n'
            '                            return None\n'
            '                # Queue the message so it will be picked up after the\n'
            '                # agent starts.\n'
            '                adapter = self._adapter_for_source(source)\n'
            '                if adapter:\n'
            '                    merge_pending_message_event(\n'
            '                        adapter._pending_messages,\n'
            '                        _quick_key,\n'
            '                        event,\n'
            '                        merge_text=True,\n'
            '                    )\n'
            '                return None\n',
        ),
        (
            '            if effective_busy_input_mode == "steer":\n'
            '                # Steer mode: inject text into the running agent mid-run via\n'
            '                # agent.steer().  Falls back to queue semantics if the payload\n'
            '                # is empty, the agent lacks steer(), or steer() rejects.\n'
            '                steer_text = (event.text or "").strip()\n'
            '                steered = False\n'
            '                if (\n'
            '                    event.message_type == MessageType.TEXT\n'
            '                    and not event.media_urls\n'
            '                    and not event.media_types\n'
            '                    and steer_text\n'
            '                    and hasattr(running_agent, "steer")\n'
            '                ):\n'
            '                    try:\n'
            '                        steered = bool(running_agent.steer(steer_text))\n'
            '                    except Exception as exc:\n'
            '                        logger.warning("PRIORITY steer failed for session %s: %s", _quick_key, exc)\n'
            '                        steered = False\n'
            '                if steered:\n'
            '                    logger.debug("PRIORITY steer for session %s", _quick_key)\n'
            '                    return None\n'
            '                logger.debug("PRIORITY steer-fallback-to-queue for session %s", _quick_key)\n'
            '                self._queue_or_replace_pending_event(_quick_key, event)\n'
            '                return None\n',
            '            if effective_busy_input_mode == "steer":\n'
            '                steer_text = await self._prepare_busy_steer_text(event)\n'
            '                _p_urls = getattr(event, "media_urls", None) or []\n'
            '                _p_img = (\n'
            '                    event.message_type == MessageType.PHOTO\n'
            '                    or any(_event_media_is_image(event, idx) for idx in range(len(_p_urls)))\n'
            '                )\n'
            '                steered = False\n'
            '                if steer_text and not _p_img:\n'
            '                    if hasattr(running_agent, "redirect_or_steer") and getattr(running_agent, "_supports_active_turn_redirect", False) is True:\n'
            '                        try:\n'
            '                            steered = bool(running_agent.redirect_or_steer(steer_text))\n'
            '                        except Exception as exc:\n'
            '                            logger.warning("PRIORITY redirect_or_steer failed for session %s: %s", _quick_key, exc)\n'
            '                            steered = False\n'
            '                    elif hasattr(running_agent, "steer"):\n'
            '                        try:\n'
            '                            steered = bool(running_agent.steer(steer_text))\n'
            '                        except Exception as exc:\n'
            '                            logger.warning("PRIORITY steer failed for session %s: %s", _quick_key, exc)\n'
            '                            steered = False\n'
            '                if steered:\n'
            '                    self._reanchor_running_turn_event(_quick_key, event)\n'
            '                    logger.debug("PRIORITY instant steer/redirect for session %s", _quick_key)\n'
            '                    return None\n'
            '                logger.debug("PRIORITY steer-fallback-to-queue for session %s", _quick_key)\n'
            '                self._queue_or_replace_pending_event(_quick_key, event)\n'
            '                return None\n',
        ),
        (
            '            state.turn.clear()\n'
            '        # Turn boundary: a running-agent slot was just released.  Persist the\n',
            '            state.turn.clear()\n'
            '        self._pop_pre_agent_steers(session_key)\n'
            '        # Turn boundary: a running-agent slot was just released.  Persist the\n',
        ),
        (
            '            self._session_state(session_key).turn.agent = agent_holder[0]\n'
            '            if self._draining:\n',
            '            self._session_state(session_key).turn.agent = agent_holder[0]\n'
            '            _race_steers = self._pop_pre_agent_steers(session_key)\n'
            '            if _race_steers:\n'
            '                _race_joined = "\\n\\n".join(s for s in _race_steers if s)\n'
            '                _live_ag = agent_holder[0]\n'
            '                if _race_joined and _live_ag is not None:\n'
            '                    _fn = getattr(_live_ag, "redirect_or_steer", None) or getattr(_live_ag, "steer", None)\n'
            '                    if callable(_fn):\n'
            '                        _fn(_race_joined)\n'
            '            if self._draining:\n',
        ),
    ],
}

DRY = "--dry-run" in sys.argv

sys.path.insert(0, str(UP))
builder = runpy.run_path(str(UP / "prepare_runtime.py"))
release_mod = runpy.run_path(str(UP / "prepare_release.py"))
layout = runpy.run_path(str(UP / "shared_runtime_layout.py"))


def derived_id(parent_id: str) -> str:
    for candidate in (
        parent_id + "-iq1",
        re.sub(r"-tgvid1k2$", "-tv1k2q1", parent_id),
        re.sub(r"-lm2-tk2$", "-lm2tkq1", parent_id),
    ):
        if candidate != parent_id and layout["RELEASE_RE"].fullmatch(candidate):
            return candidate
    raise RuntimeError(f"cannot derive a valid <=80-char id from {parent_id}")


def patch_file(path: Path, patches: list[tuple[str, str]]) -> None:
    text = path.read_text(encoding="utf-8")
    for idx, (old, new) in enumerate(patches, 1):
        cnt = text.count(old)
        if cnt != 1:
            raise RuntimeError(f"anchor #{idx} count={cnt} (expected 1) in {path}: {old[:80]!r}")
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")


CHECK = r"""
import os, threading
os.environ['HERMES_OPENROUTER_STT_ENDPOINT'] = 'http://127.0.0.1:1/stt/v1/audio/transcriptions'
import certifi
assert certifi.__version__ == '2026.10.19', f'unexpected certifi: {certifi.__version__}'
import tools.transcription_tools as t, plugins.platforms.telegram.passive_media as p
assert t.OPENROUTER_STT_ENDPOINT == p.OPENROUTER_STT_ENDPOINT == os.environ['HERMES_OPENROUTER_STT_ENDPOINT']
p.OpenRouterWhisperASR(api_key='keybroker-openrouter-xx', endpoint=p.OPENROUTER_STT_ENDPOINT)

import run_agent as ra, gateway.run as gr, agent.conversation_loop as cl

# 1. Pre-agent sentinel stash & pop
runner = object.__new__(gr.GatewayRunner)
runner._pre_agent_steers = {}
runner._pre_agent_steers_lock = threading.Lock()
assert runner._stash_pre_agent_steer('tg:123', 'first follow-up') is True
assert runner._stash_pre_agent_steer('tg:123', 'second follow-up') is True
assert runner._pop_pre_agent_steers('tg:123') == ['first follow-up', 'second follow-up']
assert runner._pop_pre_agent_steers('tg:123') == []

# 2. AIAgent.redirect_or_steer across all 4 states
ag = object.__new__(ra.AIAgent)
ag._pending_redirect_lock = threading.Lock()
ag._pending_steer_lock = threading.Lock()
ag._pending_redirect = None
ag._pending_steer = None
ag._interrupt_requested = False
ag._interrupt_message = None
ag._executing_tools = False
ag._model_request_active = threading.Event()
ag._execution_thread_id = None
ag._conversation_loop_active = False

# 2a. Inactive turn -> returns False cleanly so gateway runs fresh turn
assert ag.redirect_or_steer('after exit') is False

# 2b. Loop active, between steps (before _model_request_active) -> stashes redirect without interrupt
ag._conversation_loop_active = True
assert ag.redirect_or_steer('between steps') is True
assert ag._interrupt_requested is False
assert ag._drain_pending_redirect() == 'between steps'

# 2c. Active model request -> aborts model request & queues redirect
aborted = []
ag._active_request_abort = lambda reason: aborted.append(reason)
ag._model_request_active.set()
assert ag.redirect_or_steer('mid stream') is True
assert aborted == ['redirect_abort']
assert ag._interrupt_requested is True
assert ag._drain_pending_redirect() == 'mid stream'
ag._model_request_active.clear()
ag._interrupt_requested = False

# 2d. Executing tools -> degrades safely to steer() without aborting tools
ag._executing_tools = True
assert ag.redirect_or_steer('during tool') is True
assert ag._interrupt_requested is False
assert ag._drain_pending_steer() == 'during tool'

print(ra.__file__)
print(gr.__file__)
print(cl.__file__)
"""

results = []
for parent_id in PARENTS:
    target_id = derived_id(parent_id)
    parent = ROOT / "releases" / parent_id
    target = ROOT / "releases" / target_id
    if not parent.is_dir():
        raise RuntimeError(f"parent missing: {parent_id}")
    if target.exists():
        print("exists, skip:", target_id)
        continue
    if DRY:
        for rel, patches in PATCHES.items():
            text = (parent / "hermes-agent" / rel).read_text(encoding="utf-8")
            counts = [text.count(o) for o, _ in patches]
            print(f"== {parent_id} -> {target_id} ({len(target_id) - 7}/80 chars): {rel} anchors={counts}")
            if any(c != 1 for c in counts):
                raise RuntimeError(f"Anchor mismatch in {parent_id} / {rel}: {counts}")
        continue

    tmp = ROOT / "releases" / ("." + target_id + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        subprocess.run(["cp", "-a", "--reflink=auto", str(parent), str(tmp)], check=True)
        code = tmp / "hermes-agent"
        for rel, patches in PATCHES.items():
            patch_file(code / rel, patches)
        vlink = code / "venv"
        if vlink.is_symlink() or vlink.exists():
            vlink.unlink()
        vlink.symlink_to("../venv")

        # Upgrade certifi to 2026.10.19 (post-eMudhra distrust security bump)
        subprocess.run(
            [str(UV), "pip", "install", "--python", str(tmp / "venv/bin/python"), "certifi==2026.10.19"],
            check=True,
        )

        project = tomllib.loads((code / "pyproject.toml").read_text())["project"]
        profile = release_mod["metadata"](project)
        builder["bind_core_metadata"](profile, code, tmp / "venv")
        builder["make_readable_program_tree"](tmp)
        subprocess.run(
            [str(tmp / "venv/bin/python"), "-m", "py_compile", str(code / RA), str(code / CL), str(code / GW)],
            check=True,
        )
        manifest = builder["source_manifest"](code)
        (tmp / "code-manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2))
        runtime = json.loads((tmp / "runtime.json").read_text())
        runtime.update({
            "release_id": target_id,
            "parent_release_id": parent_id,
            "code_sha256": builder["manifest_digest"](manifest),
            "schema_rollback_compatible": True,
            "state": "building",
        })
        runtime["verification"] = {
            **dict(runtime.get("verification") or {}),
            "purpose": "instant_telegram_intake_iq1",
            "dependencies_identical": False,
            "certifi_version": "2026.10.19",
            "changed_files": [RA, CL, GW],
            "runtime_relocated_from": parent_id,
            "core_metadata_rebound": True,
        }
        (tmp / "runtime.json").write_text(json.dumps(runtime, indent=2))
        layout["validate_program_tree"](code)
        layout["validate_program_tree"](tmp / "venv")
        if builder["source_manifest"](code) != manifest:
            raise RuntimeError(f"manifest drift before publish: {target_id}")
        os.rename(tmp, target)
    except Exception:
        if tmp.exists():
            failed_dir = ROOT / "releases" / ("." + target_id + ".failed")
            if failed_dir.exists():
                shutil.rmtree(failed_dir)
            os.rename(tmp, failed_dir)
        raise

    code = target / "hermes-agent"
    venv = target / "venv"
    try:
        builder["bind_core_metadata"](profile, code, venv)
        builder["make_readable_program_tree"](target)
        layout["validate_program_tree"](code)
        layout["validate_program_tree"](venv)
        out = subprocess.check_output([str(venv / "bin/python"), "-I", "-c", CHECK], cwd="/", text=True).splitlines()
        if not all(str(code) in line for line in out[-3:]):
            raise RuntimeError(f"final import points elsewhere: {target_id}: {out}")
        if builder["source_manifest"](code) != manifest:
            raise RuntimeError(f"code manifest drift after publish: {target_id}")
    except Exception:
        failed_dir = ROOT / "releases" / ("." + target_id + ".failed")
        if failed_dir.exists():
            shutil.rmtree(failed_dir)
        os.rename(target, failed_dir)
        raise

    runtime = json.loads((target / "runtime.json").read_text())
    runtime["verification"].update({
        "final_path_metadata_rebound": True,
        "neutral_import_verified": True,
        "env_override_verified": True,
        "instant_intake_verified": True,
    })
    runtime["state"] = "ready"
    (target / "runtime.json").write_text(json.dumps(runtime, indent=2))
    results.append({"release_id": target_id, "parent": parent_id, "code_sha256": runtime["code_sha256"]})
    print(json.dumps(results[-1]), flush=True)

print("done:", len(results), "releases")
