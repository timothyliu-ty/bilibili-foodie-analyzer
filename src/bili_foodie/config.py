"""Application settings loaded from environment variables and optional .env files."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field

DEFAULT_DASHSCOPE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_QWEN_AUDIO_MODEL = "qwen3.8-omni-flash"
DEFAULT_QWEN_VISION_MODEL = "qwen3.8-flash"
DEFAULT_QWEN_SEARCH_MODEL = "qwen3.8-flash"
DEFAULT_AMAP_QPS = 2.5
PROMPT_VERSION = "v1"


def _clean_env(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


class Settings(BaseModel):
    """Runtime configuration for bili-foodie."""

    dashscope_api_key: str | None = None
    dashscope_base_url: str = DEFAULT_DASHSCOPE_BASE_URL
    qwen_audio_model: str = DEFAULT_QWEN_AUDIO_MODEL
    qwen_vision_model: str = DEFAULT_QWEN_VISION_MODEL
    qwen_search_model: str = DEFAULT_QWEN_SEARCH_MODEL
    amap_api_key: str | None = None
    amap_qps: float = Field(default=DEFAULT_AMAP_QPS, gt=0.0)
    bilibili_cookie: str | None = None
    cache_dir: Path = Field(default_factory=lambda: Path("cache"))
    prompt_version: str = PROMPT_VERSION

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "Settings":
        """Load settings from optional .env file and current process environment."""
        if env_file is not None:
            if env_file.exists():
                load_dotenv(dotenv_path=env_file, override=False)
        else:
            default_env = Path.cwd() / ".env"
            if default_env.exists():
                load_dotenv(dotenv_path=default_env, override=False)

        qps_raw = _clean_env("AMAP_QPS")
        amap_qps = float(qps_raw) if qps_raw is not None else DEFAULT_AMAP_QPS
        cache_raw = _clean_env("BILI_FOODIE_CACHE_DIR")
        cache_dir = Path(cache_raw) if cache_raw is not None else Path("cache")

        return cls(
            dashscope_api_key=_clean_env("BAILIAN_API_KEY") or _clean_env("DASHSCOPE_API_KEY"),
            dashscope_base_url=_clean_env("DASHSCOPE_BASE_URL") or DEFAULT_DASHSCOPE_BASE_URL,
            qwen_audio_model=_clean_env("QWEN_AUDIO_MODEL") or DEFAULT_QWEN_AUDIO_MODEL,
            qwen_vision_model=_clean_env("QWEN_VISION_MODEL") or DEFAULT_QWEN_VISION_MODEL,
            qwen_search_model=_clean_env("QWEN_SEARCH_MODEL") or DEFAULT_QWEN_SEARCH_MODEL,
            amap_api_key=_clean_env("AMAP_WEBSERVICE_KEY") or _clean_env("AMAP_API_KEY"),
            amap_qps=amap_qps,
            bilibili_cookie=_clean_env("BILIBILI_COOKIE"),
            cache_dir=cache_dir,
            prompt_version=_clean_env("BILI_FOODIE_PROMPT_VERSION") or PROMPT_VERSION,
        )
