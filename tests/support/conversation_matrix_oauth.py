"""Inspect NanoBot's final Responses body in the pinned SDK, without credentials or network."""

import asyncio
import base64
import hashlib
import io
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nanobot.providers import openai_codex_provider as sdk
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "integrations/nanobot-agentbridge"))
from nanobot_agentbridge import provider
from nanobot_agentbridge.shared_conversation import checked_media


async def exercise():
    model = "openai-codex/gpt-5.6-sol"
    chosen = SimpleNamespace(model=model, fallback_models=[])
    config = SimpleNamespace(resolve_preset=lambda: chosen, agents=SimpleNamespace(defaults=chosen))
    system = "仅按指定原文概括"
    prompt = "请只识别指定页。"
    output = io.BytesIO()
    Image.new("RGB", (32, 64), "green").save(output, "JPEG")
    image = output.getvalue()
    cap = {"version": 1, "model": model, "images": True, "protocol": "responses"}
    for fmt in ("image", "text"):
        transport = sdk.OpenAICodexProvider(default_model=model)
        events = []
        question = prompt if fmt == "image" else prompt + "\n已获准的文字"
        raw = image if fmt == "image" else "已获准的文字".encode()
        page = {
            "prompt": question,
            "proof": {
                "version": 1,
                "format": fmt,
                "model": model,
                "protocol": "responses",
                "order": "text,image" if fmt == "image" else "text",
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "attempts": 1,
                "number": 1,
                "page": 2,
                "promptHash": hashlib.sha256(question.encode()).hexdigest(),
            },
        }
        if fmt == "image":
            page.update(content=base64.b64encode(raw).decode(), mime="image/jpeg", width=32, height=64)
        checked_media(page, cap)

        async def stop_at_wire(url, headers, body, events=events, **kwargs):
            events.append(body)
            return sdk.LLMResponse(content="完成", finish_reason="stop")

        async def check(events=events):
            events.append("checked")

        def synthetic_identity(**kw):
            return SimpleNamespace(account_id="fixture", access="fixture")

        with (
            patch.object(provider, "make_provider", return_value=transport),
            patch.object(sdk, "get_codex_token", synthetic_identity),
            patch.object(sdk, "_request_codex", stop_at_wire),
        ):
            response = await provider.conversation_completion(
                config, system, [], "never include the confirmation", check, page=page
            )
        assert response == "完成" and len(events) == 2 and events[0] == "checked"
        body = events[1]
        assert body["model"] == "gpt-5.6-sol" and body["instructions"] == system
        assert not body.get("store") and not body.get("tools") and body["tool_choice"] == "none"
        assert not any(k in body for k in ("previous_response_id", "conversation", "prompt_cache_key"))
        (user,) = body["input"]
        assert user["role"] == "user" and user["content"][0] == {"type": "input_text", "text": question}
        if fmt == "image":
            _text, picture = user["content"]
            assert (
                picture["type"] == "input_image"
                and picture["image_url"] == "data:image/jpeg;base64," + page["content"]
            )
        else:
            assert len(user["content"]) == 1
        print("NanoBot 0.4.2 isolated Responses body verified", fmt)


if __name__ == "__main__":
    asyncio.run(exercise())
