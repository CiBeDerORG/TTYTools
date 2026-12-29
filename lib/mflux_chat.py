"""The text-only subset of OpenAI Chat Completions used by the DSH image bridge."""
from __future__ import annotations

import json
import re
import time


_DRAW = re.compile(r"^(?:画图(?:[：:]|\s)|/draw\s)")
_FILE_FIELDS = {"image", "images", "image_url", "image_urls", "attachments", "file", "files",
                "path", "image_paths", "output", "output_path", "url"}


def parse_request(body: dict) -> tuple[str, bool, str | None]:
    """Only a fresh user draw command is eligible for the native job queue."""
    if not isinstance(body, dict):
        raise ValueError("请求体必须是 JSON 对象。")
    model = body.get("model")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model):
        raise ValueError("请使用模型列表中的模型 ID。")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise ValueError("stream 必须为布尔值。")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        raise ValueError("请提供用户消息。")
    # Never replay an earlier command after tool calls or assistant turns.
    last = messages[-1]
    if last.get("role") != "user" or "tool_calls" in last or "tool_call_id" in last:
        raise ValueError("最后一条消息必须是用户文本。")
    if _FILE_FIELDS.intersection(body) or _FILE_FIELDS.intersection(last):
        raise ValueError("仅支持文生图，不接受附件、网址或文件路径参数。")
    text = last.get("content")
    if isinstance(text, list):
        for part in text:
            if (not isinstance(part, dict) or part.get("type") != "text"
                    or not isinstance(part.get("text"), str) or _FILE_FIELDS.intersection(part)):
                raise ValueError("消息仅支持纯文本，请移除图片和附件。")
        text = "\n".join(part["text"] for part in text)
    if not isinstance(text, str) or not text.strip() or "\0" in text:
        raise ValueError("请输入有效的用户文本。")
    text = text.lstrip()
    command = _DRAW.match(text)
    if not command:
        return model, stream, None
    prompt = text[command.end():].strip()
    if not prompt or len(prompt.encode("utf-8")) > 16384:
        raise ValueError("请在画图指令后填写提示词，长度不超过 16 KiB。")
    if re.search(r"(?:https?://|file:/|data:image/)", prompt, re.IGNORECASE):
        raise ValueError("文生图不支持引用网址或图片数据。")
    return model, stream, prompt


def completion(model_id: str, request_id: str, text: str) -> dict:
    return {
        "id": request_id, "model": model_id, "object": "chat.completion", "created": int(time.time()),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    }


def chunk(model_id: str, request_id: str, *, role: bool = False, text: str = "", stop: bool = False) -> bytes:
    delta = {}
    if role:
        delta["role"] = "assistant"
    if text:
        delta["content"] = text
    event = {
        "id": request_id, "model": model_id, "object": "chat.completion.chunk", "created": int(time.time()),
        "choices": [{"index": 0, "delta": delta, "finish_reason": "stop" if stop else None}],
    }
    frame = "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
    if stop:
        frame += "data: [DONE]\n\n"
    return frame.encode("utf-8")
