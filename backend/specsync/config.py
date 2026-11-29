import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .vision import (
    OpenAIResponsesVisionProvider,
    TesseractVisionProvider,
    VisionProvider,
    VisionUnavailable,
    default_vision_provider,
)


@dataclass
class Settings:
    storage_dir: Path = field(default_factory=lambda: Path(os.getenv("SPECSYNC_STORAGE_DIR", ".local/source-files")))

    @property
    def jwt_secret(self) -> str:
        secret = os.getenv("SPECSYNC_JWT_SECRET", "")
        if len(secret.encode()) < 32:
            raise RuntimeError("Set SPECSYNC_JWT_SECRET to at least 32 bytes")
        return secret


settings = Settings()


def configured_vision_provider() -> VisionProvider | None:
    mode = os.getenv("SPECSYNC_VISION_PROVIDER", "auto").strip().lower()
    language = os.getenv("SPECSYNC_TESSERACT_LANG", "eng")
    try:
        return _vision_provider(mode, language)
    except ValueError:
        raise VisionUnavailable("The vision provider configuration is invalid") from None


def _vision_provider(mode: str, language: str) -> VisionProvider | None:
    if mode == "disabled":
        return None
    if mode == "auto":
        return default_vision_provider(language=language)
    if mode == "tesseract":
        command = json.loads(os.getenv("SPECSYNC_TESSERACT_COMMAND_JSON", '["tesseract"]'))
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(argument, str) or not argument.strip() or "\x00" in argument for argument in command)
        ):
            raise ValueError("The Tesseract command must be a JSON argument list")
        return TesseractVisionProvider(command=tuple(command), language=language)
    if mode == "openai-responses":
        endpoint = os.getenv("SPECSYNC_VISION_ENDPOINT", "").strip()
        model = os.getenv("SPECSYNC_VISION_MODEL", "").strip()
        if not endpoint or not model:
            raise VisionUnavailable("The vision provider requires an endpoint and model")
        return OpenAIResponsesVisionProvider(
            endpoint=endpoint, model=model, api_key=os.getenv("SPECSYNC_VISION_API_KEY") or None
        )
    raise VisionUnavailable("The configured vision provider is unsupported")
