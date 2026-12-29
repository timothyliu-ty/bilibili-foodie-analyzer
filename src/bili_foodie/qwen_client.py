"""Alibaba Cloud Bailian (DashScope) OpenAI-compatible multimodal & search client."""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from openai import OpenAI

from bili_foodie.config import Settings
from bili_foodie.models import Keyframe, UsageStats

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def extract_json_payload(text: str) -> Any:
    """Tolerantly extract a JSON object or array from raw, fenced, or prose-wrapped LLM output."""
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Empty response text; expected JSON.")

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    candidates: list[Any] = []
    for match in _FENCE_RE.finditer(cleaned):
        candidate = match.group(1).strip()
        try:
            candidates.append(json.loads(candidate))
        except json.JSONDecodeError:
            continue

    # Balanced bracket scan for all top-level JSON objects or arrays
    idx = 0
    while idx < len(cleaned):
        ch = cleaned[idx]
        if ch not in "{[":
            idx += 1
            continue
        stack = [ch]
        in_str = False
        escape = False
        matched_end: int | None = None
        for end_idx in range(idx + 1, len(cleaned)):
            c = cleaned[end_idx]
            if in_str:
                if escape:
                    escape = False
                elif c == "\\":
                    escape = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c in "{[":
                stack.append(c)
            elif c in "}]":
                if not stack:
                    break
                top = stack[-1]
                if (top == "{" and c == "}") or (top == "[" and c == "]"):
                    stack.pop()
                    if not stack:
                        snippet = cleaned[idx : end_idx + 1]
                        try:
                            candidates.append(json.loads(snippet))
                            matched_end = end_idx
                        except json.JSONDecodeError:
                            pass
                        break
                else:
                    break
        idx = (matched_end + 1) if matched_end is not None else (idx + 1)

    if candidates:
        # Prefer JSON objects, then non-empty lists of objects, over primitive arrays like [1]
        for obj in candidates:
            if isinstance(obj, dict):
                return obj
        for obj in candidates:
            if isinstance(obj, list) and any(isinstance(x, dict) for x in obj):
                return obj
        return candidates[0]

    raise ValueError(f"Could not extract valid JSON payload from text: {cleaned[:160]!r}")


def _usage_from_obj(usage_obj: Any, llm_calls: int = 1) -> UsageStats:
    if usage_obj is None:
        return UsageStats(llm_calls=llm_calls)
    prompt = int(getattr(usage_obj, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage_obj, "completion_tokens", 0) or 0)
    total = int(getattr(usage_obj, "total_tokens", 0) or (prompt + completion))
    return UsageStats(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        llm_calls=llm_calls,
    )


def _extract_citations(response: Any) -> list[dict[str, Any]]:
    """Extract source citations from DashScope search responses when available."""
    citations: list[dict[str, Any]] = []
    # Check DashScope search_info or annotations on message / top-level response
    for container in (response, getattr(response, "model_extra", None)):
        if isinstance(container, dict):
            search_info = container.get("search_info")
            if isinstance(search_info, dict):
                results = search_info.get("search_results") or []
                if isinstance(results, list):
                    citations.extend(r for r in results if isinstance(r, dict))
    choices = getattr(response, "choices", None) or []
    if choices:
        msg = getattr(choices[0], "message", None)
        anns = getattr(msg, "annotations", None) if msg is not None else None
        if isinstance(anns, list):
            for ann in anns:
                if isinstance(ann, dict):
                    citations.append(ann)
                else:
                    url = getattr(ann, "url", None)
                    if url:
                        citations.append({"url": url})
    return citations


class BailianClient:
    """Thin wrapper over OpenAI SDK configured for Alibaba Cloud Bailian (DashScope)."""

    def __init__(
        self,
        settings: Settings,
        openai_client: Any | None = None,
        max_retries: int = 3,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.max_retries = max_retries
        self._sleep = sleep_fn
        if openai_client is not None:
            self._client = openai_client
        else:
            if not settings.dashscope_api_key:
                raise RuntimeError("DASHSCOPE_API_KEY is required to initialize BailianClient.")
            self._client = OpenAI(
                api_key=settings.dashscope_api_key,
                base_url=settings.dashscope_base_url,
                timeout=120.0,
            )

    def _call_with_retry(self, fn: Callable[[], Any]) -> Any:
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                return fn()
            except Exception as exc:
                last_err = exc
                status = getattr(exc, "status_code", None)
                if status in (429, 500, 502, 503, 504) and attempt < self.max_retries - 1:
                    self._sleep(1.5 * (2**attempt))
                    continue
                raise
        assert last_err is not None
        raise last_err

    def analyze_audio_chunk(
        self,
        chunk_path: Path,
        start_sec: float,
        end_sec: float,
        context_hint: str,
    ) -> tuple[str, UsageStats]:
        """Stream an audio chunk to Qwen-Omni (streaming-only on Bailian) and collect JSON text."""
        b64_audio = base64.b64encode(Path(chunk_path).read_bytes()).decode("ascii")
        prompt = (
            f"视频背景：{context_hint}\n"
            f"这是视频第 {start_sec:.1f}s 到 {end_sec:.1f}s 的音频片段。\n"
            "请提取UP主口播中提到的所有餐厅、小吃摊、甜品/饮品店或美食店。\n"
            "只输出严格JSON对象：{\"mentions\": [{\"name\": \"店名\", \"relative_sec\": 0, "
            "\"branch_clue\": \"街道/商圈/分店线索或null\", \"city_clue\": \"城市或null\", "
            "\"dishes\": [\"菜名\"], \"visited\": true}]}\n"
            "注意：如果只是顺口提到“下次去”但本次没去吃，visited 设为 false。"
        )
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": f"data:audio/mp3;base64,{b64_audio}",
                            "format": "mp3",
                        },
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        ]

        def _invoke() -> tuple[str, UsageStats]:
            stream = self._client.chat.completions.create(
                model=self.settings.qwen_audio_model,
                messages=messages,
                modalities=["text"],
                stream=True,
                stream_options={"include_usage": True},
            )
            parts: list[str] = []
            usage_obj = None
            for chunk in stream:
                if getattr(chunk, "usage", None) is not None:
                    usage_obj = chunk.usage
                choices = getattr(chunk, "choices", None) or []
                if choices:
                    delta = getattr(choices[0], "delta", None)
                    piece = getattr(delta, "content", None) if delta is not None else None
                    if piece:
                        parts.append(piece)
            return "".join(parts), _usage_from_obj(usage_obj, llm_calls=1)

        return self._call_with_retry(_invoke)

    def analyze_keyframe_batch(
        self,
        frames: list[Keyframe],
        context_hint: str,
    ) -> tuple[str, UsageStats]:
        """Inspect a batch of timestamped video frames for storefront signage and on-screen captions."""
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"视频背景：{context_hint}\n"
                    "请仔细识别下面按时间顺序排列的视频画面中的【店面招牌/门头】和【屏幕花字/字幕里的餐厅店名】。\n"
                    "每张图前都标注了时间戳 pts_sec。忽略非食物店铺与纯广告。\n"
                    "只输出严格JSON：{\"detections\": [{\"pts_sec\": 12.5, \"name\": \"店名\", "
                    "\"kind\": \"signage或caption\", \"branch_clue\": \"门牌/路名/分店名或null\", "
                    "\"city_clue\": \"城市或null\", \"raw_text\": \"画面看到的原始文字\"}]}"
                ),
            }
        ]
        for frame in frames:
            b64_img = base64.b64encode(Path(frame.path).read_bytes()).decode("ascii")
            content.append({"type": "text", "text": f"[frame pts_sec={frame.pts_sec:.1f}]"})
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"},
                }
            )

        def _invoke() -> tuple[str, UsageStats]:
            resp = self._client.chat.completions.create(
                model=self.settings.qwen_vision_model,
                messages=[{"role": "user", "content": content}],
                extra_body={"enable_thinking": False},
            )
            text = resp.choices[0].message.content or ""
            return text, _usage_from_obj(getattr(resp, "usage", None), llm_calls=1)

        return self._call_with_retry(_invoke)

    def chat_json(
        self,
        messages: list[dict[str, Any]],
        model: str,
        enable_search: bool = False,
    ) -> tuple[Any, list[dict[str, Any]], UsageStats]:
        """Run a non-streaming JSON chat completion (optionally with Bailian web search)."""
        extra_body: dict[str, Any] = {"enable_thinking": False}
        if enable_search:
            extra_body["enable_search"] = True
            extra_body["search_options"] = {"enable_source": True}

        def _invoke() -> tuple[Any, list[dict[str, Any]], UsageStats]:
            resp = self._client.chat.completions.create(
                model=model,
                messages=messages,
                extra_body=extra_body,
            )
            text = resp.choices[0].message.content or ""
            parsed = extract_json_payload(text)
            citations = _extract_citations(resp)
            usage = _usage_from_obj(getattr(resp, "usage", None), llm_calls=1)
            return parsed, citations, usage

        return self._call_with_retry(_invoke)

    def probe_models(self) -> dict[str, str]:
        """Run lightweight live connectivity probes for each configured Bailian model."""
        results: dict[str, str] = {}
        # 1. Text/Vision model check
        for label, model_name in [
            ("vision_model", self.settings.qwen_vision_model),
            ("search_model", self.settings.qwen_search_model),
        ]:
            resp = self._client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": "Reply OK"}],
                max_tokens=5,
                extra_body={"enable_thinking": False},
            )
            results[label] = f"OK ({model_name}: {(resp.choices[0].message.content or '').strip()[:20]})"

        # 2. Streaming audio/omni model check
        stream = self._client.chat.completions.create(
            model=self.settings.qwen_audio_model,
            messages=[{"role": "user", "content": "Reply OK"}],
            modalities=["text"],
            max_tokens=5,
            stream=True,
        )
        chunks = []
        for c in stream:
            if getattr(c, "choices", None):
                delta = getattr(c.choices[0], "delta", None)
                if delta and getattr(delta, "content", None):
                    chunks.append(delta.content)
        results["audio_model"] = f"OK ({self.settings.qwen_audio_model}: {''.join(chunks).strip()[:20]})"
        return results
