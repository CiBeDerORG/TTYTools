"""Check the DSH request boundary and OpenAI wire format without a running model."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import mflux_chat as chat

MODEL = "flux-3-image-klein-mflux-q8"
REQUEST = "chatcmpl-test"


def body(content, **extra):
    return {"model": MODEL, "messages": [{"role": "user", "content": content}], **extra}


class ChatTests(unittest.TestCase):
    def test_accepts_draw_commands_and_ignores_history_and_tools(self):
        for command in ("画图：", "画图:", "画图 ", "/draw "):
            with self.subTest(command=command):
                data = body(command + " 蓝色海岸 \n", stream=True,
                            tools=[{"type": "function", "function": {"name": "example"}}])
                data["messages"][:0] = [
                    {"role": "system", "content": "secret"},
                    {"role": "user", "content": "画图：旧请求"},
                    {"role": "assistant", "content": "old response"},
                    {"role": "tool", "content": "old tool response"},
                ]
                self.assertEqual(chat.parse_request(data), (MODEL, True, "蓝色海岸"))

    def test_text_parts_form_one_prompt(self):
        content = [{"type": "text", "text": "画图：月亮"}, {"type": "text", "text": "星星"}]
        self.assertEqual(chat.parse_request(body(content)), (MODEL, False, "月亮\n星星"))

    def test_no_implicit_generation_from_conversation_or_auxiliary_messages(self):
        for message in ("你好", "画图教程", "生成标题：画图：月亮", "/drawing a cat"):
            data = body(message)
            data["messages"].insert(0, {"role": "user", "content": "画图：旧请求"})
            self.assertEqual(chat.parse_request(data), (MODEL, False, None))
        for role in ("assistant", "tool", "system"):
            data = body("画图：旧请求")
            data["messages"].append({"role": role, "content": "画图：月亮"})
            with self.assertRaises(ValueError):
                chat.parse_request(data)

    def test_malformed_requests_fail_closed(self):
        for bad in (None, {}, [], body(""), body(None), body([]), body([3]), body("画图：  "),
                    body("/draw "), body("画图：x\0"), body("画图：" + "云" * 6000),
                    body("画图：猫", model="../bad"), body("画图：猫", model=1),
                    body("画图：猫", stream=1), body("画图：猫", stream="false"),
                    body("x", messages=[]), body("x", messages=[None])):
            with self.subTest(value=str(bad)[:80]), self.assertRaises(ValueError):
                chat.parse_request(bad)

    def test_reject_attachments_urls_and_path_parameters(self):
        for key in ("images", "attachments", "image_url", "path", "output"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                chat.parse_request(body("画图：猫", **{key: "/etc/passwd"}))
        for content in ([{"type": "text", "text": "画图：猫"}, {"type": "image_url", "image_url": {}}],
                        [{"type": "file", "file": {}}], "画图：file:///a", "/draw https://example.com"):
            with self.assertRaises(ValueError):
                chat.parse_request(body(content))

    def test_stream_reconstructs_the_non_streaming_reply_and_ends_once(self):
        text = "图像已生成\n\ndata: [DONE]\n图片"
        response = chat.completion(MODEL, REQUEST, text)
        self.assertEqual(response["object"], "chat.completion")
        expected = {"role": "assistant", "content": text}
        self.assertEqual(response["choices"], [{"index": 0, "message": expected, "finish_reason": "stop"}])
        wire = (chat.chunk(MODEL, REQUEST, role=True) + chat.chunk(MODEL, REQUEST, text=text)
                + chat.chunk(MODEL, REQUEST, stop=True))
        frames = wire.decode("utf-8").split("\n\n")
        self.assertEqual(frames[-2:], ["data: [DONE]", ""])
        events = [json.loads(frame.removeprefix("data: ")) for frame in frames[:-2]]
        for event in [response, *events]:
            self.assertEqual((event["model"], event["id"]), (MODEL, REQUEST))
            self.assertIsInstance(event["created"], int)
        for event in events:
            self.assertEqual(event["object"], "chat.completion.chunk")
        choices = [event["choices"][0] for event in events]
        self.assertEqual([item["delta"] for item in choices], [{"role": "assistant"}, {"content": text}, {}])
        self.assertEqual([item["finish_reason"] for item in choices], [None, None, "stop"])


if __name__ == "__main__":
    unittest.main()
