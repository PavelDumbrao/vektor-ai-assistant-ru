from __future__ import annotations

import base64
import mimetypes
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from agent.image_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    ImageGenProvider,
    error_response,
    resolve_aspect_ratio,
    save_b64_image,
    save_url_image,
    success_response,
)

MODEL = "nano-banana-3"
ALLOWED_MODELS = {"nano-banana-3", "gpt-image-2.6", "gpt-image-2.5"}
BASE_DEFAULT = "https://grsaiapi.com"
POLL_SECONDS = 2.0
POLL_TIMEOUT = 180.0
MAX_REFERENCE_IMAGES = 4
MAX_REFERENCE_BYTES = 12 * 1024 * 1024
MAX_FALLBACK_IMAGE_BYTES = 32 * 1024 * 1024
LINGSUAN_BASE_DEFAULT = "https://lingsuan.top"
LINGSUAN_FALLBACKS = (
    ("gpt-image-2.6", "LLM_API_KEY", "fallback_1_ls_26"),
    ("gpt-image-2.5-flare", "LLM_API_KEY", "fallback_2_ls_25"),
)
LINGSUAN_TIMEOUT = (15, 150)
ASPECT_PIXELS = {
    "square": "1024x1024",
    "landscape": "1536x1024",
    "portrait": "1024x1536",
}
ASPECT_RATIOS = {
    "square": "1:1",
    "landscape": "16:9",
    "portrait": "9:16",
}
TRUSTED_RESULT_DOMAINS = (
    "aitohumanize.com",
    "grsai-resource.com",
    "grsai.com",
    "grsai.ai",
    "grsaiapi.com",
)


def _unwrap(data: Any) -> Dict[str, Any]:
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        return data["data"]
    return data if isinstance(data, dict) else {}


def _trusted_result_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return parsed.scheme == "https" and any(
        host == item or host.endswith("." + item) for item in TRUSTED_RESULT_DOMAINS
    )


def _lingsuan_text_fallback(prompt: str, aspect: str) -> Optional[Dict[str, Any]]:
    import requests
    base = os.environ.get("LINGSUAN_IMAGE_BASE_URL", LINGSUAN_BASE_DEFAULT).strip().rstrip("/")
    for model, key_env, stage in LINGSUAN_FALLBACKS:
        key = os.environ.get(key_env, "").strip()
        if not key:
            continue
        payload = {
            "model": model,
            "prompt": str(prompt or "").strip(),
            "size": ASPECT_PIXELS.get(aspect, "1024x1024"),
            "quality": "auto",
            "output_format": "png",
            "n": 1,
            "response_format": "b64_json",
        }
        try:
            response = requests.post(
                base + "/v1/images/generations",
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                json=payload,
                timeout=LINGSUAN_TIMEOUT,
            )
        except requests.ConnectTimeout:
            continue
        except requests.Timeout:
            return error_response(
                error="Lingsuan fallback submit timed out; not trying another paid route",
                error_type="submit_uncertain",
                provider="lingsuan",
                model=model,
                prompt=prompt,
                aspect_ratio=aspect,
            )
        except requests.RequestException:
            continue
        if response.status_code != 200:
            continue
        try:
            data = response.json()
            items = data.get("data") if isinstance(data, dict) else None
            item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
            encoded = item.get("b64_json")
            img_url = item.get("url")
        except (ValueError, TypeError, IndexError):
            encoded, img_url = None, None
        if isinstance(encoded, str) and encoded.strip():
            try:
                raw = base64.b64decode(encoded, validate=True)
                if len(raw) > 32 and len(raw) <= MAX_FALLBACK_IMAGE_BYTES:
                    ext = "jpg" if raw.startswith(b"\xff\xd8") else "png"
                    saved = save_b64_image(encoded, prefix="lingsuan_image_2_6", extension=ext)
                    return success_response(
                        image=str(saved),
                        model=model,
                        prompt=prompt,
                        aspect_ratio=aspect,
                        provider="lingsuan",
                        modality="text",
                        extra={"fallback_stage": stage},
                    )
            except Exception:
                pass
        if isinstance(img_url, str) and img_url.startswith("https://"):
            try:
                saved = save_url_image(img_url, prefix="lingsuan_image_2_6", timeout=60.0)
                return success_response(
                    image=str(saved),
                    model=model,
                    prompt=prompt,
                    aspect_ratio=aspect,
                    provider="lingsuan",
                    modality="text",
                    extra={"fallback_stage": stage},
                )
            except Exception:
                pass
    return None


def _reference_value(ref: str) -> Optional[str]:
    value = str(ref or "").strip()
    if not value:
        return None
    if value.startswith(("https://", "data:image/")):
        return value
    from agent.file_safety import raise_if_read_blocked
    raise_if_read_blocked(value)
    path = Path(value)
    try:
        size = path.stat().st_size
        if size <= 0 or size > MAX_REFERENCE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    if not mime.startswith("image/"):
        return None
    return "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")


def _poll_grsai(base: str, headers: dict, submitted: dict) -> tuple[str, Optional[str]]:
    import requests
    task_id = str(submitted.get("id") or "").strip()
    if not task_id:
        return "missing_id", None
    result = submitted
    state = str(result.get("status") or "").lower()
    deadline = time.monotonic() + POLL_TIMEOUT
    terminal_states = {"succeeded", "success", "failed", "violation", "error", "cancelled", "canceled"}
    while state not in terminal_states:
        if time.monotonic() >= deadline:
            return "poll_timeout", None
        time.sleep(POLL_SECONDS)
        try:
            polled = requests.post(base + "/v1/draw/result", headers=headers, json={"id": task_id}, timeout=(15, 45))
        except requests.RequestException:
            continue
        if polled.status_code != 200:
            continue
        try:
            payload_result = polled.json()
        except ValueError:
            continue
        if isinstance(payload_result, dict) and payload_result.get("code") not in (None, 0):
            continue
        result = _unwrap(payload_result)
        state = str(result.get("status") or "").lower()
    if state not in {"succeeded", "success"}:
        return f"failed:{state}", None
    results = result.get("results") or []
    result_url = results[0].get("url") if results and isinstance(results[0], dict) else result.get("url")
    if isinstance(result_url, str) and _trusted_result_url(result_url):
        return "ok", result_url
    return "invalid_url", None


class GrsaiImageProvider(ImageGenProvider):
    @property
    def name(self) -> str:
        return "grsai"

    @property
    def display_name(self) -> str:
        return "GRSAI Nano Banana 3"

    def is_available(self) -> bool:
        return any(os.environ.get(name, "").strip() for name in ("GRSAI_API_KEY", "LLM_API_KEY"))

    def capabilities(self) -> Dict[str, Any]:
        return {"modalities": ["text", "image"], "max_reference_images": MAX_REFERENCE_IMAGES}

    def list_models(self) -> List[Dict[str, Any]]:
        return [
            {"id": "nano-banana-3", "display": "Nano Banana 3", "strengths": "Top visual & Cyrillic quality + 1..4 reference images", "price": "1200 credits/request"},
            {"id": "gpt-image-2.6", "display": "GPT Image 2.6 (Fallback)", "strengths": "Lingsuan high-detail fallback", "price": "auto"},
        ]

    def default_model(self) -> Optional[str]:
        return MODEL

    def get_setup_schema(self) -> Dict[str, Any]:
        return {
            "name": "GRSAI Nano Banana 3",
            "badge": "paid",
            "tag": "Nano Banana 3 primary + GPT Image 2.6 fallback; supports reference images",
            "env_vars": [{"key": "GRSAI_API_KEY", "prompt": "GRSAI API key", "url": "https://grsai.com/dashboard/api-keys"}],
        }

    def generate(
        self,
        prompt: str,
        aspect_ratio: str = DEFAULT_ASPECT_RATIO,
        *,
        image_url: Optional[str] = None,
        reference_image_urls: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        import requests
        key = os.environ.get("GRSAI_API_KEY", "").strip()
        base = os.environ.get("GRSAI_BASE_URL", BASE_DEFAULT).strip().rstrip("/")
        selected = str(kwargs.get("model") or MODEL).strip()
        if selected not in ALLOWED_MODELS:
            selected = MODEL
        aspect = resolve_aspect_ratio(aspect_ratio)
        refs: List[str] = []
        if image_url:
            refs.append(str(image_url))
        refs.extend(str(item) for item in (reference_image_urls or []))
        refs.extend(str(item) for item in (kwargs.get("reference_images") or []))
        encoded_refs = [v for v in (_reference_value(r) for r in refs[:MAX_REFERENCE_IMAGES]) if v]

        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}

        # 1. Primary: Grsai Nano Banana 3 (/v1/draw/nano-banana)
        if key and selected == "nano-banana-3":
            nb_payload: Dict[str, Any] = {
                "model": "nano-banana-3",
                "prompt": str(prompt or "").strip(),
                "aspectRatio": ASPECT_RATIOS.get(aspect, "1:1"),
                "imageSize": "1K",
                "webHook": "-1",
                "shutProgress": True,
            }
            if encoded_refs:
                nb_payload["urls"] = encoded_refs
            try:
                resp = requests.post(base + "/v1/draw/nano-banana", headers=headers, json=nb_payload, timeout=(15, 75))
                if resp.status_code == 200:
                    st, r_url = _poll_grsai(base, headers, _unwrap(resp.json()))
                    if st == "ok" and r_url:
                        saved = save_url_image(r_url, prefix="grsai_nano_banana_3", timeout=60.0)
                        return success_response(
                            image=str(saved),
                            model="nano-banana-3",
                            prompt=prompt,
                            aspect_ratio=aspect,
                            provider=self.name,
                            modality="image" if encoded_refs else "text",
                            extra={"imageSize": "1K", "expected_credits": 1200, "media_tag": f"MEDIA:{saved}", "delivery_instruction": f"To attach this image in Telegram, put exact line MEDIA:{saved} on its own line (never use markdown ![...]())."},
                        )
                    if st in {"missing_id", "poll_timeout"}:
                        return error_response(error=f"GRSAI nano-banana-3 {st}; not retrying paid task automatically", error_type="submit_uncertain", provider=self.name, model="nano-banana-3", prompt=prompt, aspect_ratio=aspect)
            except requests.Timeout:
                return error_response(error="GRSAI nano-banana-3 submit timed out; not retrying automatically", error_type="submit_uncertain", provider=self.name, model="nano-banana-3", prompt=prompt, aspect_ratio=aspect)
            except Exception:
                pass

        # 2. Fallback 1 (for text-to-image): Lingsuan gpt-image-2.6 -> gpt-image-2.5-flare
        if not encoded_refs:
            fb_ls = _lingsuan_text_fallback(prompt, aspect)
            if fb_ls is not None:
                return fb_ls

        # 3. Fallback 2 (supports reference images too): Grsai gpt-image-2.5 (/v1/draw/completions)
        if key:
            fb_payload = {
                "model": "gpt-image-2.5",
                "prompt": str(prompt or "").strip(),
                "aspectRatio": ASPECT_PIXELS.get(aspect, "1024x1024"),
                "quality": "low",
                "urls": encoded_refs,
                "webHook": "-1",
                "shutProgress": True,
            }
            try:
                resp2 = requests.post(base + "/v1/draw/completions", headers=headers, json=fb_payload, timeout=(15, 75))
                if resp2.status_code == 200:
                    st2, r_url2 = _poll_grsai(base, headers, _unwrap(resp2.json()))
                    if st2 == "ok" and r_url2:
                        saved2 = save_url_image(r_url2, prefix="grsai_gpt_image_2_5", timeout=60.0)
                        return success_response(
                            image=str(saved2),
                            model="gpt-image-2.5",
                            prompt=prompt,
                            aspect_ratio=aspect,
                            provider=self.name,
                            modality="image" if encoded_refs else "text",
                            extra={"fallback_stage": "fallback_3_grsai_25", "expected_credits": 600},
                        )
            except requests.Timeout:
                return error_response(error="GRSAI fallback submit timed out", error_type="submit_uncertain", provider=self.name, model="gpt-image-2.5", prompt=prompt, aspect_ratio=aspect)
            except Exception:
                pass

        return error_response(error="All image generation routes exhausted", error_type="fallback_exhausted", provider=self.name, model=MODEL, prompt=prompt, aspect_ratio=aspect)


def register(ctx: Any) -> None:
    ctx.register_image_gen_provider(GrsaiImageProvider())
