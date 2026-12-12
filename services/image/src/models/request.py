from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

# Enough for a few views of one subject (front / back / side); every image is
# downloaded per request and sent upstream inline, so more costs latency and size.
MAX_REFERENCE_IMAGES = 3
_MODEL_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_./:-]{1,120}$")
ImageQuality = Literal["standard", "high"]


class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=10000, description="Text prompt")
    model: str | None = Field(
        None, max_length=120, description="Image model ID; see GET /v1/models. Overrides quality when set."
    )
    quality: ImageQuality | None = Field(
        None,
        description="Model preference: standard selects the configured standard-tier model for everyday images "
        "and edits; high selects the configured high-quality model for polished final images. "
        "Omit both model and quality to use the service default. Explicit model takes priority. "
        "Resolution is controlled separately by size; text or reference images alone do not require high. "
        "Fallback rules still apply; model in the response reports the actual producer.",
    )
    aspect_ratio: str = Field("1:1", description="Aspect ratio e.g. 16:9. Seedream range: 1:16 to 16:1.")
    size: str = Field(
        "1024x1024",
        description="Pixel budget as WxH; aspect_ratio controls shape. Seedream fits the budget to its model's "
        "limits; Gemini does not use size. Default 1024x1024.",
    )
    style: str | None = Field(None, max_length=200, description="Style hint e.g. watercolor")
    fallback_model: str | None = Field(
        None,
        max_length=120,
        description="Model to retry with if the primary model's content filter blocks the request or its "
        "provider is unavailable. Omitted: the service's DEFAULT_FALLBACK_MODEL chain, tried in order. "
        "Generation timeouts may use the next backup within the remaining total budget, without resending "
        "to the timed-out model. A submitted timed-out request may still be billed. 'none': no fallback.",
    )
    grounding: bool = Field(
        False,
        description="Let the model use Google Search (web, plus image search where the model supports it; "
        "see search_types in /v1/models) to draw recent products, "
        "places and events accurately. Ignored by models without search support; "
        "see grounding_used in the response.",
    )
    reference_images: list[str] | None = Field(
        None,
        max_length=MAX_REFERENCE_IMAGES,
        description=f"Up to {MAX_REFERENCE_IMAGES} public http(s) image URLs (PNG/JPEG/WebP, <= 4 MB each) "
        "the model should follow, e.g. the real product's look or an image to edit.",
    )
    reference_subject: str | None = Field(
        None,
        max_length=200,
        description="The specific real-world object to draw accurately, e.g. a product model ('iPhone 18 Pro'). "
        "When set, the service searches for real photos of it and passes the best match as a reference image "
        "(after any reference_images, within the 3-image limit). Never inferred from the prompt.",
    )
    no_cache: bool = Field(
        False,
        description="Skip the cache and generate a new image (e.g. regenerate). The result still replaces the cache entry.",
    )

    @field_validator("model", "fallback_model", mode="before")
    @classmethod
    def normalize_empty_model(cls, v: object) -> object:
        return None if v == "" else v

    @field_validator("model", "fallback_model")
    @classmethod
    def validate_model_identifier(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not _MODEL_NAME_PATTERN.fullmatch(v):
            raise ValueError("model identifier contains invalid characters")
        return v

    @field_validator("reference_images")
    @classmethod
    def validate_reference_images(cls, v: list[str] | None) -> list[str] | None:
        if not v:
            return None
        for url in v:
            if not re.fullmatch(r"https?://\S+", url):
                raise ValueError("reference_images must be http(s) URLs")
        return v

    @field_validator("reference_subject")
    @classmethod
    def strip_reference_subject(cls, v: str | None) -> str | None:
        v = " ".join(v.split()) if v else None
        return v or None

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, v: str) -> str:
        # min_length 看的是去空格前的原值：全是空格的 prompt 以前会一路发到上游（占限流、花额度）
        v = v.strip()
        if not v:
            raise ValueError("prompt must not be blank")
        return v

    @field_validator("aspect_ratio")
    @classmethod
    def validate_aspect_ratio(cls, v: str) -> str:
        if not re.fullmatch(r"\d{1,5}:\d{1,5}", v):
            raise ValueError("aspect_ratio must match pattern N:N (e.g. 16:9)")
        if any(int(side) == 0 for side in v.split(":")):
            raise ValueError("aspect_ratio dimensions must be positive")
        return v

    @field_validator("size")
    @classmethod
    def validate_size(cls, v: str) -> str:
        m = re.fullmatch(r"(\d{1,5})x(\d{1,5})", v)
        if not m:
            raise ValueError("size must match pattern WxH (e.g. 1024x1024)")
        w, h = int(m.group(1)), int(m.group(2))
        if w > 2048 or h > 2048:
            raise ValueError("maximum dimension is 2048 per side")
        if w < 1 or h < 1:
            raise ValueError("dimensions must be positive")
        return v
