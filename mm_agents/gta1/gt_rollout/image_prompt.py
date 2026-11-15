"""Image prompt helpers for GT-rollout policy/judge calls."""

from __future__ import annotations

from typing import Dict, Optional

from mm_agents.gta1.utils.image_utils import (
    encode_screenshot_canonical,
    get_resize_factor,
)


def _agent_policy_model(agent) -> Optional[str]:
    return getattr(agent, "policy_model", getattr(agent, "planner_model", None))


def _message_builder(agent):
    return getattr(agent, "message_builder", None)


def _use_webp(agent, message_builder) -> bool:
    return bool(
        getattr(
            message_builder,
            "use_webp",
            getattr(agent, "use_webp", False),
        )
    )


def _screenshot_mime(agent, message_builder, use_webp: bool) -> str:
    return str(
        getattr(
            message_builder,
            "_screenshot_mime",
            getattr(
                agent,
                "_screenshot_mime",
                "image/webp" if use_webp else "image/png",
            ),
        )
    )


def _max_image_pixels(agent, message_builder):
    return getattr(
        message_builder,
        "max_image_pixels",
        getattr(agent, "max_image_pixels", None),
    )


def _resize_factor(agent, message_builder) -> int:
    return int(
        getattr(
            message_builder,
            "resize_factor",
            get_resize_factor(_agent_policy_model(agent)),
        )
    )


def _debug_no_images(agent, message_builder) -> bool:
    return bool(
        getattr(
            message_builder,
            "debug_no_images",
            getattr(agent, "debug_no_images", False),
        )
    )


def _image_url_part(agent, message_builder, encoded: str, use_webp: bool) -> Dict:
    mime = _screenshot_mime(agent, message_builder, use_webp)
    return {
        "type": "image_url",
        "image_url": {
            "url": f"data:{mime};base64,{encoded}",
            "detail": "high",
        },
    }


def build_preprocessed_observation_screenshot_part(agent, obs: Dict) -> Dict:
    """Build an image part from an observation, reusing policy encoding if present."""
    message_builder = _message_builder(agent)
    if _debug_no_images(agent, message_builder):
        return {
            "type": "text",
            "text": "[Image omitted for debug (GTA1_DEBUG_IMAGES=0).]\n",
        }

    if isinstance(obs, dict) and message_builder is not None:
        cached_fn = getattr(message_builder, "_cached_encoded_screenshot", None)
        if callable(cached_fn):
            cached = cached_fn(obs)
            if isinstance(cached, str) and cached:
                return _image_url_part(
                    agent,
                    message_builder,
                    cached,
                    _use_webp(agent, message_builder),
                )

    screenshot = obs.get("screenshot") if isinstance(obs, dict) else None
    return build_preprocessed_screenshot_part(agent, screenshot)


def build_preprocessed_screenshot_part(agent, screenshot: bytes) -> Dict:
    """Build a policy-preprocessed image_url part for rollout prompts.

    This mirrors vanilla policy screenshot handling: resize through
    ``encode_screenshot_canonical`` (or the agent's MessageBuilder encoder),
    apply the policy ``max_image_pixels`` cap, use the model-specific resize
    factor, and emit the same MIME/detail shape used by policy prompts.
    """
    message_builder = _message_builder(agent)
    if _debug_no_images(agent, message_builder):
        return {
            "type": "text",
            "text": "[Image omitted for debug (GTA1_DEBUG_IMAGES=0).]\n",
        }

    if screenshot is None or not isinstance(screenshot, (bytes, bytearray)):
        return {"type": "text", "text": "[Screenshot unavailable (corrupt image).]\n"}

    use_webp = _use_webp(agent, message_builder)
    max_pixels = _max_image_pixels(agent, message_builder)
    resize_factor = _resize_factor(agent, message_builder)
    encode_fn = (
        getattr(message_builder, "encode_screenshot_fn", None)
        if message_builder is not None
        else None
    ) or encode_screenshot_canonical
    encoded = encode_fn(
        screenshot,
        use_webp=use_webp,
        max_pixels=max_pixels,
        resize_factor=resize_factor,
    )
    if encoded is None:
        return {"type": "text", "text": "[Screenshot unavailable (corrupt image).]\n"}

    return _image_url_part(agent, message_builder, encoded, use_webp)
