"""SDNext provider for image generation (Amendment 2, Step 2).

Why this module exists: Step 1 landed the ComfyUI road
(:mod:`runmal.plugins.comfy_image`) -- the AI-composed prompt
(``compose_image_prompt``, reused here UNCHANGED) rendered through
a ComfyUI workflow graph on the house picture computer. Volmarr's
standing ruling is that SDNext is the preferred runner on that
machine wherever it can do the job, so this module is the SDNext
road in the same plugin provider shape
(:class:`runmal.plugins.image_generation.GeneratedImage` in /
out): only the renderer swaps, the prompt road does not.

SDNext speaks the A1111-style API: one call,
``POST {base}/sdapi/v1/txt2img``, answers with base64 PNGs.
There is no workflow graph, no queue/poll/fetch dance.

Model selection: the config's checkpoint is carried PER REQUEST
in the txt2img payload's ``override_settings`` field
(``sd_model_checkpoint``), NOT via ``POST /sdapi/v1/options``.
The options endpoint mutates the server's global state for every
other client of that SDNext instance; ``override_settings``
scopes the choice to this one generation and the server restores
its own checkpoint afterwards. When the config names no model,
no override is sent and the server's current checkpoint draws.

Configuration is data, never code literals (house Law 7): the
SDNext base URL and generation settings come from
``sdnext_image.json`` in the Runmal data dir
(``RUNMAL_DATA_DIR``-aware), with ``RUNMAL_SDNEXT_URL`` as an
environment override for the base URL only. No address is
written anywhere in this file.

Backend selection: ``comfy_image.json`` (the Step-1 config file,
same pattern) may carry a ``backend`` key -- ``"sdnext"`` or
``"comfyui"``. SDNext is the DEFAULT: a missing file, a missing
key, or an unrecognised value all select SDNext.
:func:`build_image_provider` returns the selected provider.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
from dataclasses import dataclass
from pathlib import Path

from runmal.assets.imaging import sniff_image
from runmal.plugins.image_generation import GeneratedImage, ImageProviderError

CONFIG_FILENAME = "sdnext_image.json"
BACKEND_CONFIG_FILENAME = "comfy_image.json"
ROAD_SDNEXT = "sdnext_diffusion"
PROVIDER_ID = "sdnext"
BACKEND_SDNEXT = "sdnext"
BACKEND_COMFYUI = "comfyui"
DEFAULT_BACKEND = BACKEND_SDNEXT

# SDXL-era house defaults for the SDNext road: DPM++ 2M at 20
# steps / CFG 7 is the standard SDXL recipe on the model cards
# of the checkpoints the house SDNext actually holds.
DEFAULT_MODEL = ""
DEFAULT_STEPS = 20
DEFAULT_CFG = 7.0
DEFAULT_SAMPLER = "DPM++ 2M"
DEFAULT_WIDTH = 832
DEFAULT_HEIGHT = 1216
DEFAULT_NEGATIVE = "text, watermark, duplicate person, cropped hands, cropped feet"
DEFAULT_TIMEOUT = 900


def _data_dir() -> Path:
    from runmal.auth import data_dir

    return data_dir()


@dataclass(frozen=True)
class SDNextConfig:
    base_url: str = ""
    model: str = DEFAULT_MODEL
    steps: int = DEFAULT_STEPS
    cfg_scale: float = DEFAULT_CFG
    sampler_name: str = DEFAULT_SAMPLER
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    negative_prompt: str = DEFAULT_NEGATIVE
    timeout_seconds: int = DEFAULT_TIMEOUT


def _read_json_object(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return doc if isinstance(doc, dict) else {}


def load_sdnext_config(data_dir=None) -> SDNextConfig:
    """Read ``sdnext_image.json`` from the data dir (missing file =
    unconfigured: empty base_url, and the provider refuses plainly)."""
    base = Path(data_dir) if data_dir else _data_dir()
    raw = _read_json_object(base / CONFIG_FILENAME)
    base_url = os.environ.get("RUNMAL_SDNEXT_URL") or raw.get("base_url") or ""
    if not isinstance(base_url, str):
        base_url = ""

    def _str(key, default):
        value = raw.get(key)
        return value if isinstance(value, str) and value else default

    def _int(key, default):
        value = raw.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else default

    def _num(key, default):
        value = raw.get(key)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default

    return SDNextConfig(
        base_url=base_url.rstrip("/"),
        model=_str("model", DEFAULT_MODEL),
        steps=_int("steps", DEFAULT_STEPS),
        cfg_scale=_num("cfg_scale", DEFAULT_CFG),
        sampler_name=_str("sampler_name", DEFAULT_SAMPLER),
        width=_int("width", DEFAULT_WIDTH),
        height=_int("height", DEFAULT_HEIGHT),
        negative_prompt=_str("negative_prompt", DEFAULT_NEGATIVE),
        timeout_seconds=_int("timeout_seconds", DEFAULT_TIMEOUT),
    )


def load_image_backend(data_dir=None) -> str:
    """The selected image backend: ``"sdnext"`` (the default) or
    ``"comfyui"``, from the ``backend`` key of ``comfy_image.json``
    in the data dir. Anything else -- no file, no key, an unknown
    value -- selects the SDNext default."""
    base = Path(data_dir) if data_dir else _data_dir()
    raw = _read_json_object(base / BACKEND_CONFIG_FILENAME)
    value = raw.get("backend")
    if isinstance(value, str) and value.strip().lower() == BACKEND_COMFYUI:
        return BACKEND_COMFYUI
    return BACKEND_SDNEXT


def build_txt2img_payload(request, *, config: SDNextConfig) -> dict:
    """The SDNext txt2img request body for one generation.

    The checkpoint travels in ``override_settings`` (per-request;
    see the module docstring) and only when the config names one.
    """
    payload = {
        "prompt": request.prompt,
        "negative_prompt": request.negative_prompt or config.negative_prompt,
        "steps": config.steps,
        "cfg_scale": config.cfg_scale,
        "width": request.width,
        "height": request.height,
        "sampler_name": config.sampler_name,
        "seed": request.seed,
        "batch_size": 1,
        "n_iter": 1,
    }
    if config.model:
        payload["override_settings"] = {"sd_model_checkpoint": config.model}
        payload["override_settings_restore_afterwards"] = True
    return payload


def _http_json(url, payload=None, timeout=60):
    import urllib.request

    if payload is None:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def decode_sdnext_image(doc) -> bytes:
    """Decode the first base64 image of an SDNext txt2img reply.

    Raises ImageProviderError on every non-image outcome: a reply
    that is not an object, an empty/missing ``images`` list, a
    non-string entry, undecodable base64, or bytes that do not
    sniff as a recognisable image."""
    if not isinstance(doc, dict):
        raise ImageProviderError(f"SDNext returned a non-object reply: {type(doc).__name__}")
    images = doc.get("images")
    if not isinstance(images, list) or not images:
        raise ImageProviderError("SDNext returned no images")
    first = images[0]
    if not isinstance(first, str) or not first:
        raise ImageProviderError("SDNext returned a non-string image entry")
    encoded = first.split(",", 1)[1] if first.startswith("data:") else first
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageProviderError("SDNext image was not valid base64") from exc
    info = sniff_image(data)
    if info.format == "unknown" or info.error:
        raise ImageProviderError(
            f"SDNext returned bytes that are not a recognisable image "
            f"(format={info.format!r}, error={info.error!r})")
    return data


class SDNextProvider:
    """The plugin-shaped provider over the house SDNext road.

    Transport is injectable for the battery; production uses
    urllib in a worker thread. The endpoint comes from operator
    config (the tailnet picture computer) -- it is host wiring,
    never a code literal.
    """

    provider_id = PROVIDER_ID
    road = ROAD_SDNEXT

    def __init__(self, config, *, post_json=None):
        if not config.base_url:
            raise ValueError(
                "SDNext base_url is not configured: set base_url in "
                f"{CONFIG_FILENAME} in the data dir or RUNMAL_SDNEXT_URL")
        self.config = config
        self.endpoint = config.base_url
        self.model = config.model or "sdnext"
        self._post_json = post_json or _http_json

    async def generate(self, request):
        payload = build_txt2img_payload(request, config=self.config)
        try:
            doc = await asyncio.to_thread(
                self._post_json, f"{self.endpoint}/sdapi/v1/txt2img",
                payload, self.config.timeout_seconds)
        except ImageProviderError:
            raise
        except Exception as exc:
            raise ImageProviderError(
                f"SDNext txt2img failed: {type(exc).__name__}") from exc
        data = decode_sdnext_image(doc)
        return GeneratedImage(
            data=data, provider=self.provider_id, model=self.model,
            endpoint=self.endpoint, road=self.road)


def build_image_provider(data_dir=None, *, sdnext_config=None, comfy_config=None):
    """Build the provider for the backend selected in config
    (:func:`load_image_backend`; SDNext unless ``comfy_image.json``
    names ``"backend": "comfyui"``). Explicit configs outrank the
    data-dir files, the test seam."""
    backend = load_image_backend(data_dir)
    if backend == BACKEND_COMFYUI:
        from runmal.plugins.comfy_image import ComfyUIProvider, load_comfy_config

        return ComfyUIProvider(comfy_config or load_comfy_config(data_dir))
    return SDNextProvider(sdnext_config or load_sdnext_config(data_dir))


__all__ = [
    "BACKEND_COMFYUI",
    "BACKEND_CONFIG_FILENAME",
    "BACKEND_SDNEXT",
    "CONFIG_FILENAME",
    "DEFAULT_BACKEND",
    "PROVIDER_ID",
    "ROAD_SDNEXT",
    "SDNextConfig",
    "SDNextProvider",
    "build_image_provider",
    "build_txt2img_payload",
    "decode_sdnext_image",
    "load_image_backend",
    "load_sdnext_config",
]
