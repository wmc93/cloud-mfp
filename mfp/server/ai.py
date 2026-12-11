"""Scan naming and classification with Claude (vision + JSON schema output).

Credentials come from the environment the way the Anthropic SDK resolves them (ANTHROPIC_API_KEY,
ANTHROPIC_AUTH_TOKEN or an ``ant auth login`` profile). Without credentials, or on any API error, the
caller falls back to a timestamp title, so scanning never depends on the API being reachable.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os

from PIL import Image

log = logging.getLogger(__name__)

MODEL = os.environ.get("MFP_AI_MODEL", "claude-opus-5-5")
CATEGORIES = ["帳單", "收據發票", "合約", "醫療", "學校", "證件", "名片", "信件", "筆記", "照片", "其他"]
SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "檔名用的標題，40 字以內，不含副檔名"},
        "category": {"type": "string", "enum": CATEGORIES},
        "date": {"type": "string", "description": "文件上的主要日期 YYYY-MM-DD；沒有就空字串"},
        "summary": {"type": "string", "description": "一到兩句繁體中文摘要"},
        "sensitive": {"type": "boolean", "description": "是否含身分證字號、帳號、病歷等敏感個資"},
    },
    "required": ["title", "category", "date", "summary", "sensitive"],
    "additionalProperties": False,
}
SYSTEM = ("你負責替家用事務機掃描進來的文件命名與分類。只根據影像內容判斷，用繁體中文回答。"
          "標題要能讓人一眼認出文件，例如「台電電費 2026-11 1,234 元」。不要在標題或摘要中寫出完整的"
          "身分證字號、帳號或卡號。")


def _jpeg_b64(png_bytes: bytes, max_edge: int = 1568) -> str:
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    img.thumbnail((max_edge, max_edge))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return base64.standard_b64encode(buf.getvalue()).decode()


def describe_scan(png_bytes: bytes) -> dict | None:
    """Return {title, category, date, summary, sensitive} or None when the API is unavailable."""
    if os.environ.get("MFP_AI_DISABLED") == "1":
        return None
    try:
        import anthropic
    except ImportError:
        return None
    try:
        client = anthropic.Anthropic(max_retries=1, timeout=60)
        # Server-side refusal fallback: a declined request is re-run on a fallback model inside the same call.
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=2048,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            system=SYSTEM,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": _jpeg_b64(png_bytes)}},
                {"type": "text", "text": "請替這份掃描文件命名並分類。"},
            ]}],
        )
    except anthropic.AuthenticationError:
        log.info("no Claude credentials; using fallback scan title")
        return None
    except anthropic.APIStatusError as exc:
        log.warning("Claude API error %s: %s", exc.status_code, exc.message)
        return None
    except (anthropic.APIConnectionError, TypeError) as exc:
        # TypeError: the SDK found no credentials at all.
        log.info("Claude API unavailable: %s", exc)
        return None
    if response.stop_reason == "refusal":
        return None
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except ValueError:
        log.warning("Claude returned non-JSON scan description")
        return None
    if data.get("category") not in CATEGORIES:
        data["category"] = "其他"
    data["model"] = response.model
    return data
