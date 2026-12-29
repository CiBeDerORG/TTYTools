"""Exercise the component queue against a pinned, loopback-only Hub substitute."""
import hashlib
import http.server
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import image_download_queue as images
import model_download_hf as hf
import model_download_queue as q


def component(repo, revision, role, path, content, fmt, version=""):
    directory = isinstance(content, dict)
    name = path.rsplit("/", 1)[-1]
    files = []
    for local, data in (content if directory else {name: content}).items():
        remote = f"{path}/{local}" if directory else path
        item = {"rfilename": remote, "size": len(data)}
        if local.endswith(".json"):
            item["blobId"] = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
        else:
            item["lfs"] = {"sha256": hashlib.sha256(data).hexdigest()}
        files.append(hf.manifest_file(item, local))
    return dict(repo=repo, revision=revision, role=role, name=name, files=files,
                format=fmt, version=version)


class ImageTransferTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / "external models"
        self.root.mkdir()
        self.identity = {"uuid": "test", "relative": self.root.name}
        self.stack.enter_context(patch.object(q, "ROOT", self.base / "state"))
        self.stack.enter_context(patch.object(q, "repository_identity", return_value=self.identity))
        self.stack.enter_context(patch.object(q, "mounted_repository", return_value=self.root))
        self.stack.enter_context(patch.object(q.common, "get_logger"))
        self.stack.enter_context(patch.object(hf, "token", return_value=""))
        self.stack.enter_context(patch.object(hf, "resolve_url", side_effect=AssertionError("offline")))
        self.weights = b"GGUF" + b"tiny model" * 200
        self.encoder = b"shared text encoder" * 200
        self.main = component("example/omni", "a" * 40, "diffusion_models",
                              "omni_v0.2/qwen-image-2.1-omni-v0.2-Q8_0.gguf", self.weights, "GGUF", "v0.2")
        self.shared = component("example/common", "b" * 40, "text_encoders",
                                "split_files/text_encoders/qwen3vl_8b.safetensors",
                                self.encoder, "ComfyUI")
        self.parts = {"config.json": b'{"_class_name":"TinyTransformer"}',
                      "diffusion_pytorch_model.safetensors": b"full precision" * 200}
        self.model = component("example/omni", "a" * 40, "diffusion_models",
                               "omni_v0.2/tiny-pipeline-BF16", self.parts, "Diffusers", "v0.2")

    def enqueue(self, title, *components):
        return images.enqueue_bundle(self.root, self.identity, title, list(components), hf.OFFICIAL)

    def destination(self, item):
        return self.root / "Image" / item["role"] / item["name"]

    def serve(self, payloads, pause_tid=None):
        requests = []
        ranges = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path = unquote(self.path)
                requests.append(path)
                if path not in payloads:
                    self.send_error(404)
                    return
                data = payloads[path]
                request_range = self.headers.get("Range", "")
                ranges.append(request_range)
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", request_range)
                start, end = 0, len(data) - 1
                if match:
                    start, end = int(match[1]), int(match[2] or end)
                self.send_response(206 if match else 200)
                if match:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                if pause_tid and len(requests) == 1:
                    # Leave at least one complete 1 MiB piece in aria2's control file.
                    self.wfile.write(data[:1536 * 1024])
                    q.request(pause_tid, "pause")
                    # Keep this response open until aria2 closes its socket on shutdown.
                    self.connection.settimeout(15)
                    self.connection.recv(1)
                    return
                try:
                    self.wfile.write(data[start:end + 1])
                except ConnectionError:
                    # aria2 can close its initial size probe to start a ranged GET.
                    if not pause_tid or match:
                        raise

            def log_message(self, *args):
                pass

        server = self.stack.enter_context(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.stack.callback(thread.join, timeout=5)
        self.stack.callback(server.shutdown)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cfg = dict(q.DEFAULTS, port=sock.getsockname()[1])
        self.stack.enter_context(patch.object(q, "settings", return_value=cfg))
        self.stack.enter_context(patch.dict(os.environ, no_proxy="127.0.0.1", NO_PROXY="127.0.0.1"))

        def local_url(base, repo, revision, name):
            self.assertEqual(base, hf.OFFICIAL)
            return f"http://127.0.0.1:{server.server_port}/{repo}/resolve/{revision}/{name}"

        self.stack.enter_context(patch.object(hf, "resolve_url", local_url))
        return requests, ranges

    @unittest.skipUnless(shutil.which("aria2c"), "aria2c not installed")
    def test_real_aria2_shared_encoder_and_independent_pinned_downloads(self):
        first = self.enqueue("Omni GGUF", self.main, self.shared)
        second = self.enqueue("Omni Diffusers", self.model, self.shared)
        self.assertEqual((len(first), len(second), len(q.tasks())), (2, 2, 3))
        self.assertEqual(images.preview(self.root, self.identity, [self.model, self.shared])["reserved"],
                         len(self.weights) + len(self.encoder) + sum(map(len, self.parts.values())))
        encoder_id, = set(first) & set(second)
        main_id, = set(first) - set(second)
        model_id, = set(second) - set(first)
        q.request(main_id, "pause")
        # A completed file from a previous attempt is absent on the server.
        stage = q.staging(self.root, q.get_task(model_id))
        stage.mkdir(parents=True, exist_ok=True)
        (stage / "config.json").write_bytes(self.parts["config.json"])
        q.update(model_id, done=len(self.parts["config.json"]))
        q.request(model_id, "pause")
        self.assertEqual(images.preview(self.root, self.identity, [self.model, self.shared])["missing"],
                         len(self.parts["diffusion_pytorch_model.safetensors"]) + len(self.encoder))
        self.assertCountEqual(self.enqueue("Omni Diffusers", self.model, self.shared), second)
        payloads = {
            f"/example/common/resolve/{'b' * 40}/split_files/text_encoders/qwen3vl_8b.safetensors": self.encoder,
            f"/example/omni/resolve/{'a' * 40}/omni_v0.2/qwen-image-2.1-omni-v0.2-Q8_0.gguf": self.weights,
            f"/example/omni/resolve/{'a' * 40}/omni_v0.2/tiny-pipeline-BF16/diffusion_pytorch_model.safetensors":
                self.parts["diffusion_pytorch_model.safetensors"],
        }
        requests, _ = self.serve(payloads)
        for tid in (encoder_id, model_id):
            q.run_task(q.get_task(tid))
        self.assertEqual(q.get_task(main_id)["state"], "paused")
        self.assertFalse(self.destination(self.main).exists())
        self.assertEqual(self.enqueue("Omni GGUF", self.main, self.shared), [main_id])
        q.run_task(q.get_task(main_id))
        self.assertCountEqual(requests, list(payloads))
        self.assertEqual(self.destination(self.main).read_bytes(), self.weights)
        self.assertEqual(self.destination(self.shared).read_bytes(), self.encoder)
        for name, data in self.parts.items():
            self.assertEqual((self.destination(self.model) / name).read_bytes(), data)
        for task in q.tasks():
            self.assertEqual(task["state"], "complete")
            self.assertEqual(task["done"], task["total"])
            self.assertFalse(q.staging(self.root, task).exists())
        self.assertEqual(self.enqueue("Omni Diffusers", self.model, self.shared), [])

    @unittest.skipUnless(shutil.which("aria2c"), "aria2c not installed")
    def test_real_aria2_resumes_a_partial_file_with_http_range(self):
        data = b"GGUF" + bytes(range(256)) * 12288
        item = component("example/omni", "a" * 40, "diffusion_models",
                         "omni_v0.2/qwen-image-2.1-omni-v0.2-Q6_K.gguf", data, "GGUF", "v0.2")
        tid, = self.enqueue("resume", item)
        url = f"/example/omni/resolve/{'a' * 40}/omni_v0.2/qwen-image-2.1-omni-v0.2-Q6_K.gguf"
        requests, ranges = self.serve({url: data}, pause_tid=tid)
        task = q.get_task(tid)
        q.run_task(task)
        q.settle(tid)
        self.assertEqual(q.get_task(tid)["state"], "paused")
        self.assertFalse(self.destination(item).exists())
        stage = q.staging(self.root, task)
        self.assertTrue((stage / (item["name"] + ".aria2")).is_file())
        self.assertEqual(self.enqueue("resume", item), [tid])
        q.run_task(q.get_task(tid))
        self.assertEqual(q.get_task(tid)["state"], "complete")
        self.assertGreaterEqual(len(requests), 2)
        self.assertRegex(ranges[-1], r"^bytes=[1-9]\d*-")
        self.assertEqual(self.destination(item).read_bytes(), data)
        self.assertFalse(stage.exists())

    def test_invalid_component_cannot_create_or_redirect_a_task(self):
        for changes in ({"revision": "main"}, {"role": "../outside"}, {"name": "../tiny.gguf"},
                        {"files": [dict(self.main["files"][0], name="../tiny.gguf")]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.enqueue("bad", dict(self.main, **changes))
        self.assertFalse(q.tasks())
        tid, = self.enqueue("ok", self.main)
        task = q.get_task(tid)
        task["files"][0]["name"] = "../escape.gguf"
        with self.assertRaises(ValueError):
            q.run_task(task)
        self.assertFalse(q.staging(self.root, task).exists())

    def test_destination_conflicts_never_overwrite_or_merge(self):
        dest = self.destination(self.main)
        dest.parent.mkdir(parents=True)
        original = b"X" * len(self.weights)
        dest.write_bytes(original)
        with self.assertRaises((RuntimeError, ValueError)):
            self.enqueue("bad hash", self.main)
        self.assertEqual(dest.read_bytes(), original)
        target = self.destination(self.model)
        target.mkdir()
        (target / "config.json").write_bytes(self.parts["config.json"])
        with self.assertRaises(ValueError):
            self.enqueue("incomplete", self.model)
        self.assertFalse((target / "diffusion_pytorch_model.safetensors").exists())
        self.assertFalse(q.tasks())

    def test_other_revision_cannot_take_over_pending_encoder(self):
        tid, = self.enqueue("shared", self.shared)
        q.request(tid, "pause")
        old = q.get_task(tid)
        with self.assertRaises(ValueError):
            self.enqueue("new revision", self.main, dict(self.shared, revision="c" * 40))
        self.assertEqual(q.tasks(), [old])
        self.assertEqual(len(list((self.root / "Image/manifests").glob("*.json"))), 1)

    def test_manifest_write_failure_rolls_back_new_and_resumed_tasks(self):
        tid, = self.enqueue("shared", self.shared)
        q.request(tid, "pause")
        old = q.get_task(tid)
        write_json = q.write_json

        def fail_manifest(path, data):
            if path.parent == self.root / "Image/manifests":
                raise OSError("disk full")
            write_json(path, data)

        with patch.object(q, "write_json", fail_manifest), self.assertRaisesRegex(OSError, "disk full"):
            self.enqueue("new bundle", self.main, self.shared)
        self.assertEqual(q.tasks(), [old])
        self.assertEqual(len(list((self.root / "Image/manifests").glob("*.json"))), 1)

    def test_rejects_changed_parent_and_unexpected_staged_files(self):
        tid, = self.enqueue("test", self.model)
        task = q.get_task(tid)
        stage = q.staging(self.root, task)
        stage.mkdir(parents=True, exist_ok=True)
        for name, data in self.parts.items():
            (stage / name).write_bytes(data)
        extra = stage / "unexpected.safetensors"
        extra.write_bytes(b"extra")
        with self.assertRaises((RuntimeError, ValueError)):
            q.run_task(task)
        self.assertFalse(self.destination(self.model).exists())
        extra.unlink()
        outside = self.base / "unrelated"
        outside.mkdir()
        parent = self.destination(self.model).parent
        parent.parent.mkdir(parents=True, exist_ok=True)
        if parent.exists():
            parent.rmdir()
        parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaises((OSError, RuntimeError, ValueError)):
            q.run_task(task)
        self.assertEqual(list(outside.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
