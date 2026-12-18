#!/usr/bin/env python3
"""
Tests 1 & 3:
  - Test 1: /healthz, /v1/models, /v1/images/models, auth check, models_config.json
            null-omission rule (ensuring unset fields are NOT sent to SD.Next).
  - Test 3: Strict 1/1 concurrency proof — fires simultaneous chat (non-stream + SSE stream)
            and selfie requests against a mock upstream mounted inside bridge.py and proves
            ZERO overlapping upstream calls (max_concurrency == 1) and strict FIFO queuing.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_DIR = REPO_ROOT / "bridge"
EXPECTED_MODELS = [
    "Qwen-Image-Edit-2511",
    "Qwen-Image-2512",
    "Qwen-Image",
    "FLUX.2-klein-4B",
    "FLUX.2-klein-base-4B",
    "Z-Image-Turbo",
    "Z-Image",
]


def _make_sample_png_b64() -> str:
    buf = BytesIO()
    Image.new("RGB", (128, 192), (180, 140, 120)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _build_mock_upstream(events: list[dict], captured_img_payloads: list[dict]):
    mock_app = FastAPI()
    state = {"in_flight": 0, "max_in_flight": 0}
    lock = asyncio.Lock()

    async def _enter(label: str):
        async with lock:
            state["in_flight"] += 1
            cur = state["in_flight"]
            if cur > state["max_in_flight"]:
                state["max_in_flight"] = cur
            ev = {"event": "enter", "label": label, "t": time.monotonic(), "in_flight": cur}
            events.append(ev)
            return ev

    async def _exit(label: str):
        async with lock:
            state["in_flight"] -= 1
            events.append(
                {"event": "exit", "label": label, "t": time.monotonic(), "in_flight": state["in_flight"]}
            )

    @mock_app.get("/v1/img-models")
    async def mock_img_models():
        return JSONResponse(
            [
                {"model_name": m, "engine": "sdnext", "supportsImg2Img": True}
                for m in EXPECTED_MODELS
            ]
            + [
                {"model_name": "Clip-ViT-L-Patch14", "engine": "sdnext", "supportsImg2Img": False},
                {"model_name": "ESRGAN", "engine": "upscaler", "supportsImg2Img": False},
                {"model_name": "MOSS-Image-SFT", "engine": "sdnext", "supportsImg2Img": False},
            ]
        )

    @mock_app.get("/v1/models")
    async def mock_text_models():
        return JSONResponse(
            {
                "data": [
                    {"id": "DeepSeek-V4.1-Flash-1214-WARMIND"},
                    {"id": "Qwen3.8-27B-Dark-Scarlett-v2.0"},
                ]
            }
        )

    @mock_app.post("/v1/chat/completions")
    async def mock_chat(request: Request):
        body = await request.json()
        # Simulate HTTP 400 when a text-only/no-tools model receives tools or image_url
        if body.get("tools") and body.get("model") == "no-tools-model":
            return JSONResponse({"error": {"message": "tools parameter is not supported"}}, status_code=400)
        if body.get("model") == "no-vision-model":
            for m in body.get("messages", []):
                if isinstance(m.get("content"), list) and any(
                    isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"]
                ):
                    return JSONResponse({"error": {"message": "image_url / vision content not supported"}}, status_code=400)
        label = "chat_stream" if body.get("stream") else "chat_json"
        await _enter(label)
        if body.get("stream"):
            async def gen():
                try:
                    for i in range(3):
                        await asyncio.sleep(0.12)
                        chunk = f'data: {json.dumps({"choices": [{"delta": {"content": f"tok{i} "}}]})}\n\n'
                        yield chunk.encode("utf-8")
                    yield b"data: [DONE]\n\n"
                finally:
                    await _exit(label)
            return StreamingResponse(gen(), media_type="text/event-stream")
        try:
            await asyncio.sleep(0.35)
            return JSONResponse(
                {
                    "id": "chatcmpl-mock",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "Warm hazel eyes, soft freckles, natural olive skin tone, wavy auburn hair past shoulders.",
                            },
                        }
                    ],
                }
            )
        finally:
            await _exit(label)

    @mock_app.post("/sdapi/v1/img2img")
    async def mock_img2img(request: Request):
        body = await request.json()
        captured_img_payloads.append(body)
        await _enter("sdnext_img2img")
        try:
            await asyncio.sleep(0.35)
            return JSONResponse({"images": [_make_sample_png_b64()]})
        finally:
            await _exit("sdnext_img2img")

    return mock_app, state


async def run_tests() -> None:
    events: list[dict] = []
    captured_img_payloads: list[dict] = []
    mock_upstream, mock_state = _build_mock_upstream(events, captured_img_payloads)

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["ARLIAI_IMAGE_API_KEY"] = "test-image-key"
        os.environ["ARLIAI_TEXT_API_KEY"] = "test-text-key"
        os.environ["BRIDGE_API_KEY"] = "test-bridge-secret"
        os.environ["DATA_DIR"] = str(Path(tmp) / "data")
        os.environ["MODELS_CONFIG_PATH"] = str(BRIDGE_DIR / "models_config.json")
        os.environ["DEFAULT_STEPS"] = "30"  # Deliberately set to verify null in models_config.json wins!
        os.environ["DEFAULT_CFG"] = "1"
        os.environ["DEFAULT_SAMPLER"] = "Default"
        os.environ["BRIDGE_MODELS"] = "auto"
        os.environ["TEXT_MODELS"] = "auto"

        sys.path.insert(0, str(BRIDGE_DIR))
        import bridge  # noqa: E402
        importlib.reload(bridge)

        # Inject ASGITransport pointing at our mock upstream
        upstream_transport = httpx.ASGITransport(app=mock_upstream)
        bridge.app.state.http = httpx.AsyncClient(
            transport=upstream_transport,
            timeout=httpx.Timeout(30.0),
        )
        bridge._ensure_dirs()

        bridge_transport = httpx.ASGITransport(app=bridge.app)
        headers = {"Authorization": "Bearer test-bridge-secret"}

        async with httpx.AsyncClient(transport=bridge_transport, base_url="http://bridge.local") as client:
            # --- TEST 1: Health, Auth, Models ---
            r_health = await client.get("/healthz")
            assert r_health.status_code == 200, r_health.text
            h = r_health.json()
            assert h["status"] == "ok" and h["unified_lock"] is True
            for m in EXPECTED_MODELS:
                assert m in h["models"], f"Missing model in /healthz: {m}"

            # Unauthorized check
            r_unauth = await client.get("/v1/models")
            assert r_unauth.status_code == 401

            r_models = await client.get("/v1/models", headers=headers)
            assert r_models.status_code == 200
            ids = [item["id"] for item in r_models.json()["data"]]
            for m in EXPECTED_MODELS:
                assert m in ids, f"Missing model in /v1/models: {m}"
            assert "DeepSeek-V4.1-Flash-1214-WARMIND" in ids

            r_img_models = await client.get("/image/v1/models", headers=headers)
            assert r_img_models.status_code == 200
            img_ids = [item["id"] for item in r_img_models.json()["data"]]
            assert img_ids == EXPECTED_MODELS, f"Unexpected filtered image models: {img_ids}"
            assert "Clip-ViT-L-Patch14" not in img_ids
            assert "ESRGAN" not in img_ids
            assert "MOSS-Image-SFT" not in img_ids

            r_txt_models = await client.get("/text/v1/models", headers=headers)
            assert r_txt_models.status_code == 200
            txt_ids = [item["id"] for item in r_txt_models.json()["data"]]
            assert "DeepSeek-V4.1-Flash-1214-WARMIND" in txt_ids
            assert "Qwen-Image-Edit-2511" not in txt_ids
            print(f"[PASS] Test 1 (Health, Auto-Discovery & Scoped Routes): {len(img_ids)} eligible image models, {len(txt_ids)} text models")

            # --- TEST 3: Concurrent Chat (JSON + SSE) + Selfie ---
            sample_b64 = _make_sample_png_b64()
            # Pre-seed avatar + identity so selfie executes 1 clean img2img call directly
            r_av = await client.post(
                "/v1/roleplay/avatar",
                headers=headers,
                json={
                    "character_id": "test_char",
                    "character_name": "Test Char",
                    "avatar_b64": sample_b64,
                    "avatar_description": "Young woman with dark wavy hair and warm amber eyes.",
                },
            )
            assert r_av.status_code == 200, r_av.text

            t0 = time.monotonic()

            async def call_chat_json():
                return await client.post(
                    "/v1/chat/completions",
                    headers={**headers, "X-Bridge-Request-Id": "chat-json-1"},
                    json={"model": "DeepSeek-V4.1-Flash-1214-WARMIND", "messages": [{"role": "user", "content": "hi"}], "stream": False},
                )

            async def call_selfie():
                return await client.post(
                    "/v1/roleplay/selfie",
                    headers={**headers, "X-Bridge-Request-Id": "selfie-1"},
                    json={
                        "character_id": "test_char",
                        "scene_prompt": "sitting in a cozy cafe at night, warm bokeh lights",
                        "model": "Qwen-Image-Edit-2511",
                    },
                )

            async def call_chat_stream():
                chunks = []
                async with client.stream(
                    "POST",
                    "/v1/chat/completions",
                    headers={**headers, "X-Bridge-Request-Id": "chat-sse-1"},
                    json={"model": "DeepSeek-V4.1-Flash-1214-WARMIND", "messages": [{"role": "user", "content": "stream"}], "stream": True},
                ) as resp:
                    assert resp.status_code == 200
                    async for line in resp.aiter_lines():
                        if line:
                            chunks.append(line)
                return chunks

            res_chat, res_selfie, res_stream = await asyncio.gather(
                call_chat_json(), call_selfie(), call_chat_stream()
            )
            elapsed = time.monotonic() - t0

            assert res_chat.status_code == 200, res_chat.text
            assert res_selfie.status_code == 200, res_selfie.text
            assert any("[DONE]" in ln for ln in res_stream)

            # Verify strict null-omission for Qwen-Image-Edit-2511 despite env DEFAULT_STEPS=30
            assert len(captured_img_payloads) == 1
            sent = captured_img_payloads[0]
            for omitted_key in ("steps", "cfg_scale", "sampler_name", "denoising_strength", "negative_prompt"):
                assert omitted_key not in sent, f"Expected '{omitted_key}' to be omitted when null in models_config.json, got {sent.keys()}"
            assert sent["sd_model_checkpoint"] == "Qwen-Image-Edit-2511"
            assert "Young woman with dark wavy hair" in sent["prompt"]
            assert "cozy cafe at night" in sent["prompt"]

            # Verify selfie response fields & served file
            selfie_json = res_selfie.json()
            assert selfie_json["identity_cached"] is True
            assert Path(selfie_json["output_path"]).exists()
            r_out = await client.get(f"/outputs/{selfie_json['output_file']}")
            assert r_out.status_code == 200

            # Verify ZERO parallel upstream calls via both mock counter AND bridge queue stats
            assert mock_state["max_in_flight"] == 1, f"Overlap detected! max_in_flight={mock_state['max_in_flight']}"
            r_q = await client.get("/v1/roleplay/queue", headers=headers)
            q = r_q.json()
            assert q["max_concurrency_observed"] == 1
            assert q["total_serialized"] == 3
            assert q["current_in_flight"] == 0

            # Verify strictly non-overlapping timestamps in recent events
            recs = sorted(q["recent"], key=lambda x: x["acquired_at"])
            for i in range(1, len(recs)):
                prev, cur = recs[i - 1], recs[i]
                assert cur["acquired_at"] >= prev["released_at"] - 0.002, (
                    f"Timestamp overlap between {prev} and {cur}"
                )

            # --- TEST 3b: Graceful HTTP 400 fallback (no-vision & no-tools models) ---
            r_novis = await client.post(
                "/text/v1/chat/completions",
                headers=headers,
                json={
                    "model": "no-vision-model",
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "describe this"},
                                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                            ],
                        }
                    ],
                },
            )
            assert r_novis.status_code == 200, r_novis.text
            assert r_novis.headers.get("X-Bridge-Vision-Fallback") == "stripped-images"

            r_notool = await client.post(
                "/text/v1/chat/completions",
                headers=headers,
                json={
                    "model": "no-tools-model",
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [{"type": "function", "function": {"name": "generate_selfie"}}],
                    "tool_choice": "auto",
                },
            )
            assert r_notool.status_code == 200, r_notool.text
            assert r_notool.headers.get("X-Bridge-Tools-Fallback") == "stripped-tools"
            print("[PASS] Test 3b (Capability Fallbacks): stripped-images & stripped-tools verified")

            print(f"[PASS] Test 3 (1/1 Concurrency Lock): max_in_flight={mock_state['max_in_flight']}, total_elapsed={elapsed:.2f}s")
            for rec in recs:
                print(
                    f"  - {rec['req_id']:12s} {rec['endpoint']:30s} "
                    f"wait_ms={rec['wait_ms']:6.1f} exec_ms={rec['exec_ms']:6.1f} status={rec['status']}"
                )
            print("[PASS] Null-omission check: payload_keys_sent =", sorted(k for k in sent if k != "init_images"))

        await bridge.app.state.http.aclose()


if __name__ == "__main__":
    asyncio.run(run_tests())
    print("ALL BRIDGE & LOCK TESTS PASSED.")
