"""Offline coverage for ComfyUI's native prompt, queue and history endpoints."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import comfy_workflow as workflow


GRAPH = {"1": {"class_type": "SaveImage", "inputs": {"filename_prefix": "测试"}}}
QUEUE = {"queue_running": [[0, "current"]], "queue_pending": [[1, "next"], [2, "last"]]}


def response(data, status=200):
    result = Mock(status=status)
    result.read.return_value = data if isinstance(data, bytes) else json.dumps(data).encode()
    return result


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "图片 工作流.json"
        self.output = StringIO()
        stdout = redirect_stdout(self.output)
        stdout.__enter__()
        self.addCleanup(stdout.__exit__, None, None, None)
        connect = patch("http.client.HTTPConnection")
        self.connect = connect.start()
        self.addCleanup(connect.stop)
        self.client = self.connect.return_value

    def submit(self, data, confirm="y"):
        self.path.write_text(json.dumps(data), encoding="utf-8-sig")
        with patch("builtins.input", side_effect=[self.path.as_posix(), confirm]):
            workflow.submit()

    def test_raw_graph_and_api_body_submit_only_the_graph(self):
        for data in (GRAPH, {"prompt": GRAPH, "extra_data": {"tokens": "secret"}, "front": True}):
            self.connect.reset_mock()
            self.client.getresponse.return_value = response({"prompt_id": "submitted"})
            self.submit(data)
            self.connect.assert_called_once_with("127.0.0.1", 8188, timeout=15)
            method, path, body, headers = self.client.request.call_args.args
            self.assertEqual((method, path), ("POST", "/prompt"))
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(json.loads(body), {"prompt": GRAPH})
            self.client.close.assert_called_once()
            for expected in (self.path.name, "1 个节点", "submitted"):
                self.assertIn(expected, self.output.getvalue())

    def test_decline_or_blank_path_does_not_send(self):
        self.submit(GRAPH, "")
        with patch("builtins.input", return_value=""):
            workflow.submit()
        self.connect.assert_not_called()

    def test_unsuitable_graphs_and_size_limit_never_post(self):
        with self.assertRaisesRegex(ValueError, r"Export \(API\)"):
            self.submit({"nodes": [], "links": []})
        for invalid in (None, {}, [], {"1": {}}, {"prompt": {"1": {"class_type": "A", "inputs": []}}}):
            with self.assertRaises(ValueError):
                self.submit(invalid)
        self.path.write_bytes(b"{")
        with self.assertRaisesRegex(ValueError, "JSON"):
            workflow._read_graph(self.path)
        self.path.write_bytes(b" " * (workflow.MAX_WORKFLOW + 1))
        with self.assertRaisesRegex(ValueError, "4 MiB"):
            workflow._read_graph(self.path)
        self.connect.assert_not_called()

    def test_failed_validation_and_missing_job_id_never_report_success(self):
        self.client.getresponse.side_effect = [
            response({"error": {"message": "Missing node", "details": "CheckpointLoader"}}, 400),
            response({}),
        ]
        with self.assertRaisesRegex(RuntimeError, "400.*Missing node.*CheckpointLoader"):
            self.submit(GRAPH)
        with self.assertRaisesRegex(RuntimeError, "任务 ID"):
            self.submit(GRAPH)
        self.assertNotIn("已加入", self.output.getvalue())

    def test_unknown_queue_never_counts_as_idle(self):
        self.client.getresponse.side_effect = [
            response(QUEUE), response({"queue_running": [], "queue_pending": []}),
            response({"queue_running": []}), response({"queue_running": [], "queue_pending": {}}),
            response(b"not JSON"), response(QUEUE, 503), TimeoutError(),
        ]
        self.assertEqual(workflow.queue_counts(port=19000), (1, 2))
        self.connect.assert_called_once_with("127.0.0.1", 19000, timeout=2)
        self.client.request.assert_called_once_with("GET", "/queue")
        self.assertEqual(workflow.queue_counts(), (0, 0))
        for _ in range(5):
            with self.assertRaises(RuntimeError):
                workflow.queue_counts()
        self.assertEqual(self.client.close.call_count, 7)

    def test_history_shows_jobs_and_output_images_only(self):
        images = [{"filename": "final.png", "subfolder": "相册", "type": "output"},
                  {"filename": "preview.png", "type": "temp"},
                  {"filename": "outside.png", "subfolder": "..", "type": "output"}]
        records = {"old": {"status": {"status_str": "error"}, "outputs": {}},
                   "new": {"status": {"status_str": "success"}, "outputs": {"9": {"images": images}}}}
        self.client.getresponse.side_effect = [response(QUEUE), response(records)]
        workflow.history()
        self.assertEqual(self.client.request.call_args_list,
                         [call("GET", "/queue"), call("GET", "/history?max_items=10")])
        output = self.output.getvalue()
        for expected in ("current", "next", "已完成", "失败", str(workflow.OUTPUT_DIR / "相册/final.png")):
            self.assertIn(expected, output)
        self.assertLess(output.index("new"), output.index("old"))
        self.assertNotIn("preview.png", output)
        self.assertNotIn("outside.png", output)


if __name__ == "__main__":
    unittest.main()
