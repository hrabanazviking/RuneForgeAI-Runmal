"""Amendment 2, Step 2 battery: SDNext provider + backend selection.

Transport is an injected fake at the seam the module declares
(the live end-to-end proof is recorded in the campaign state
log); everything else -- the txt2img payload shape, the base64
decode + image sniff, the config defaults, the backend
selection -- is the real code under test."""
import asyncio
import base64
import json

import pytest

from runmal.plugins.image_generation import ImageProviderError, ImageRequest, render_deterministic_png
from runmal.plugins.sdnext_image import (
    SDNextConfig,
    SDNextProvider,
    build_image_provider,
    build_txt2img_payload,
    decode_sdnext_image,
    load_image_backend,
    load_sdnext_config,
)


def _config(**over):
    return SDNextConfig(base_url="http://sdnext.test:7861", **over)


def _png_b64(prompt="x", seed=1):
    return base64.b64encode(render_deterministic_png(prompt, "", seed, 16)).decode()


def test_payload_is_the_sdnext_txt2img_shape():
    payload = build_txt2img_payload(
        ImageRequest(prompt="a fjord at dawn", negative_prompt="blurry",
                     width=832, height=1216, seed=7),
        config=_config(model="RealVisXL_V5.0_fp16", steps=20, cfg_scale=7.0,
                       sampler_name="DPM++ 2M"))
    assert payload["prompt"] == "a fjord at dawn"
    assert payload["negative_prompt"] == "blurry"
    assert payload["steps"] == 20
    assert payload["cfg_scale"] == 7.0
    assert payload["width"] == 832
    assert payload["height"] == 1216
    assert payload["sampler_name"] == "DPM++ 2M"
    assert payload["seed"] == 7
    # The checkpoint rides per-request, never as global state.
    assert payload["override_settings"] == {"sd_model_checkpoint": "RealVisXL_V5.0_fp16"}
    assert payload["override_settings_restore_afterwards"] is True


def test_payload_omits_override_and_falls_back_to_config_negative():
    payload = build_txt2img_payload(
        ImageRequest(prompt="a fjord at dawn"), config=_config())
    assert "override_settings" not in payload
    assert payload["negative_prompt"]  # the config default negative


def test_config_comes_from_data_file_not_code(tmp_path):
    (tmp_path / "sdnext_image.json").write_text(json.dumps({
        "base_url": "http://192.0.2.10:7861", "model": "Other.safetensors",
        "steps": 30, "sampler_name": "Euler a"}), encoding="utf-8")
    cfg = load_sdnext_config(tmp_path)
    assert cfg.base_url == "http://192.0.2.10:7861"
    assert cfg.model == "Other.safetensors"
    assert cfg.steps == 30
    assert cfg.sampler_name == "Euler a"
    assert cfg.cfg_scale == 7.0  # SDXL recipe default survives


def test_unconfigured_provider_refuses_plainly():
    with pytest.raises(ValueError, match="not configured"):
        SDNextProvider(SDNextConfig(base_url=""))


def test_backend_defaults_to_sdnext(tmp_path):
    assert load_image_backend(tmp_path) == "sdnext"
    (tmp_path / "comfy_image.json").write_text(json.dumps({}), encoding="utf-8")
    assert load_image_backend(tmp_path) == "sdnext"
    (tmp_path / "comfy_image.json").write_text(
        json.dumps({"backend": "nonsense"}), encoding="utf-8")
    assert load_image_backend(tmp_path) == "sdnext"


def test_backend_selection_reads_comfy_config(tmp_path):
    (tmp_path / "comfy_image.json").write_text(
        json.dumps({"backend": "comfyui"}), encoding="utf-8")
    assert load_image_backend(tmp_path) == "comfyui"
    provider = build_image_provider(
        tmp_path,
        sdnext_config=_config(),
        comfy_config=_comfy_config())
    assert provider.provider_id == "comfyui"
    assert provider.road == "comfyui_diffusion"


def _comfy_config():
    from runmal.plugins.comfy_image import ComfyConfig

    return ComfyConfig(base_url="http://comfy.test:8188")


def test_build_provider_defaults_to_sdnext(tmp_path):
    provider = build_image_provider(tmp_path, sdnext_config=_config())
    assert provider.provider_id == "sdnext"
    assert provider.road == "sdnext_diffusion"


def test_provider_posts_and_decodes_base64_png():
    calls = {}

    def post_json(url, payload, timeout):
        calls["post"] = (url, payload, timeout)
        return {"images": [_png_b64()], "parameters": {}, "info": ""}

    provider = SDNextProvider(_config(model="RealVisXL_V5.0_fp16"), post_json=post_json)
    result = asyncio.run(provider.generate(
        ImageRequest(prompt="a fjord at dawn", width=832, height=1216, seed=7)))
    assert result.provider == "sdnext"
    assert result.road == "sdnext_diffusion"
    assert result.model == "RealVisXL_V5.0_fp16"
    assert result.data == render_deterministic_png("x", "", 1, 16)
    url, payload, _timeout = calls["post"]
    assert url.endswith("/sdapi/v1/txt2img")
    assert payload["prompt"] == "a fjord at dawn"


def test_decode_accepts_data_uri_prefix():
    doc = {"images": ["data:image/png;base64," + _png_b64()]}
    assert decode_sdnext_image(doc) == render_deterministic_png("x", "", 1, 16)


def test_decode_rejects_non_image_replies():
    with pytest.raises(ImageProviderError, match="no images"):
        decode_sdnext_image({"images": []})
    with pytest.raises(ImageProviderError, match="not valid base64"):
        decode_sdnext_image({"images": ["!!! not base64 !!!"]})
    not_an_image = base64.b64encode(b"plain text, no picture").decode()
    with pytest.raises(ImageProviderError, match="not a recognisable image"):
        decode_sdnext_image({"images": [not_an_image]})
    with pytest.raises(ImageProviderError, match="non-object"):
        decode_sdnext_image(["nope"])


def test_transport_failure_is_a_provider_error():
    def post_json(url, payload, timeout):
        raise ConnectionError("refused")

    provider = SDNextProvider(_config(), post_json=post_json)
    with pytest.raises(ImageProviderError, match="SDNext txt2img failed"):
        asyncio.run(provider.generate(ImageRequest(prompt="a fjord at dawn")))


def test_empty_images_reply_is_a_provider_error():
    def post_json(url, payload, timeout):
        return {"images": []}

    provider = SDNextProvider(_config(), post_json=post_json)
    with pytest.raises(ImageProviderError, match="no images"):
        asyncio.run(provider.generate(ImageRequest(prompt="a fjord at dawn")))
