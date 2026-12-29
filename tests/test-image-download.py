import functools
import hashlib
import http.server
import importlib.util
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))
import model_download_hf as hf
import model_download_queue as queue

spec = importlib.util.spec_from_file_location("menu", LIB / "model-download.py")
menu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(menu)

REPO = "mflux-community/flux2-klein-4b-mflux-q8"
REV = "a" * 40


def write_files(root, data):
    for name, content in data.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def entry(name, content):
    item = {"rfilename": name, "size": len(content)}
    if name.endswith(".safetensors"):
        item["lfs"] = {"sha256": hashlib.sha256(content).hexdigest()}
    else:
        header = f"blob {len(content)}\0".encode()
        item["blobId"] = hashlib.sha1(header + content).hexdigest()
    return item


class ImageDownloadTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / "external models"
        self.root.mkdir()
        self.identity = {"uuid": "test", "relative": "external models"}
        stack.enter_context(patch.object(queue, "ROOT", self.base / "state"))
        stack.enter_context(patch.object(queue, "repository_identity", return_value=self.identity))
        stack.enter_context(patch.object(queue, "mounted_repository", return_value=self.root))
        stack.enter_context(patch.object(hf, "token", return_value=""))
        stack.enter_context(patch.object(queue.common, "get_logger"))
        self.data = {"tokenizer/tokenizer.json": b"{}", "scheduler/scheduler_config.json": b"{}"}
        for component in ("transformer", "text_encoder", "vae"):
            self.data[component + "/0.safetensors"] = component.encode() * 500
            self.data[component + "/model.safetensors.index.json"] = b'{"weight_map":{"x":"0.safetensors"}}'
        self.siblings = [entry(k, v) for k, v in self.data.items()]
        self.files = hf.groups(REPO, self.siblings)["IMAGE-Q8"]
        self.dest = self.root / REPO / "IMAGE-Q8"

    def enqueue(self):
        return queue.enqueue(REPO, REV, "IMAGE-Q8", self.files, hf.OFFICIAL, kind="image")

    def test_menu_shortcut_rejects_unexpected_flat_repository(self):
        llm = [entry("config.json", b"{}"), entry("model.safetensors", b"weights")]
        with patch.object(menu.sys, "platform", "darwin"), patch.object(queue, "publish_module"), \
                patch("builtins.input", side_effect=["8", "3", "3", "Q5", "0"]), \
                patch.object(hf, "model_info", return_value=(REV, llm)) as info, \
                patch.object(queue, "service_start") as start:
            self.assertEqual(menu.main(), 0)
            info.assert_called_once_with(hf.OFFICIAL, "mflux-community/flux-3-image-klein-mflux-q5", "")
            start.assert_not_called()
            self.assertFalse(queue.tasks())

    def test_shortcut_search_and_url_use_the_same_image_task(self):
        for action, answers in ((menu.choose_image_model, ["1", "", "y"]),
                                (lambda: menu.choose_model(True), ["klein", "1", "y"]),
                                (lambda: menu.choose_model(False), [hf.OFFICIAL + "/" + REPO, "y"])):
            with self.subTest(answers=answers), patch("builtins.input", side_effect=answers), \
                    patch.object(hf, "model_info", return_value=(REV, self.siblings)) as info, \
                    patch.object(hf, "search", return_value=[REPO]), \
                    patch.object(hf, "projectors", side_effect=AssertionError), \
                    patch.object(menu, "ensure_aria2", return_value=True), \
                    patch.object(queue, "service_start") as start:
                action()
                info.assert_called_once_with(hf.OFFICIAL, REPO, "")
                start.assert_called_once()
                task, = queue.tasks()
                self.assertEqual((task["kind"], task["revision"], task["files"]), ("image", REV, self.files))
                self.assertEqual(queue.target(self.root, task), self.dest)

    def test_shortcut_selects_precision_and_respects_declined_download(self):
        with patch("builtins.input", side_effect=["5", "4", "n"]), \
                patch.object(hf, "model_info", return_value=(REV, self.siblings)) as info, \
                patch.object(menu, "ensure_aria2") as ensure:
            menu.choose_image_model()
            info.assert_called_once_with(hf.OFFICIAL, "mflux-community/qwen-image-2-1-turbo-mflux-q4", "")
            ensure.assert_not_called()
            self.assertFalse(queue.tasks())

    def test_rejects_unpinned_and_tampered_manifests_before_writing(self):
        for kind, revision, quant in (("image", "main", "IMAGE-Q8"), ("image", REV, "Q8"),
                                      ("model", REV, "MLX"), ("visual", REV, "Q8")):
            with self.assertRaises(ValueError):
                queue.enqueue(REPO, revision, quant, self.files, hf.OFFICIAL, kind=kind)
        task = queue.get_task(self.enqueue())
        task["files"][0]["name"] = "../escape"
        with self.assertRaises(ValueError):
            queue.run_task(task)
        self.assertFalse(queue.staging(self.root, task).exists())

    def test_ancestor_symlinks_are_not_followed(self):
        task = queue.get_task(self.enqueue())
        stage = queue.staging(self.root, task)
        outside = self.base / "unrelated"
        outside.mkdir()
        stage.mkdir(parents=True)
        (stage / "transformer").symlink_to(outside, target_is_directory=True)
        with self.assertRaises((OSError, ValueError, RuntimeError)):
            queue.run_task(task)
        self.assertEqual(list(outside.iterdir()), [])
        write_files(self.dest, self.data)
        (self.dest / "vae").rename(outside / "vae")
        (self.dest / "vae").symlink_to(outside / "vae", target_is_directory=True)
        self.assertFalse(queue.verify_directory(self.dest, self.files))
        with self.assertRaises(ValueError):
            self.enqueue()

    def test_atomic_import_checks_nested_tree_and_existing_hashes(self):
        task = queue.get_task(self.enqueue())
        stage = queue.staging(self.root, task)
        write_files(stage, self.data)
        extra = stage / "vae/unexpected"
        extra.mkdir()
        with self.assertRaisesRegex(RuntimeError, "清单"):
            queue.run_task(task)
        self.assertFalse(self.dest.exists())
        extra.rmdir()
        queue.run_task(task)
        self.assertFalse(stage.exists())
        self.assertIsNone(self.enqueue())
        shard = self.dest / "vae/0.safetensors"
        shard.write_bytes(b"X" * shard.stat().st_size)
        with self.assertRaises(ValueError):
            self.enqueue()
        self.assertTrue(shard.read_bytes().startswith(b"X"))
        shard.unlink()
        with self.assertRaises(ValueError):
            self.enqueue()
        self.assertFalse(shard.exists())

    def test_index_with_missing_shard_prevents_publication_even_if_hashes_match(self):
        self.data["vae/model.safetensors.index.json"] = b'{"weight_map":{"x":"1.safetensors"}}'
        self.files = hf.groups(REPO, [entry(k, v) for k, v in self.data.items()])["IMAGE-Q8"]
        task = queue.get_task(self.enqueue())
        stage = queue.staging(self.root, task)
        write_files(stage, self.data)
        with self.assertRaisesRegex(RuntimeError, "1.safetensors"):
            queue.run_task(task)
        self.assertFalse(self.dest.exists())
        self.assertTrue(stage.exists())

    @unittest.skipUnless(shutil.which("aria2c"), "aria2c not installed")
    def test_real_aria2_resumes_without_flattening_same_name_shards(self):
        tid = self.enqueue()
        task = queue.get_task(tid)
        stage = queue.staging(self.root, task)
        # One component is already on disk and no longer available from the server.
        done = "text_encoder/0.safetensors"
        write_files(stage, {done: self.data[done]})
        queue.update(tid, done=len(self.data[done]))
        queue.request(tid, "pause")
        self.assertEqual(self.enqueue(), tid)
        reserved, _ = queue.check_batch_space(self.root, self.identity, REPO,
                                               {"IMAGE-Q8": self.files}, revision=REV)
        self.assertEqual(reserved, task["total"] - len(self.data[done]))
        remote = self.base / "server"
        write_files(remote, {k: v for k, v in self.data.items() if k != done})
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(remote))
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    cfg = dict(queue.DEFAULTS, port=sock.getsockname()[1])
                def local_url(base, repo, rev, name):
                    self.assertEqual((repo, rev), (REPO, REV))
                    return f"http://127.0.0.1:{server.server_port}/{name}"
                with patch.object(queue, "settings", return_value=cfg), patch.object(hf, "resolve_url", local_url):
                    queue.run_task(queue.get_task(tid))
            finally:
                server.shutdown()
                thread.join(timeout=5)
        self.assertEqual(queue.get_task(tid)["state"], "complete")
        self.assertFalse(stage.exists())
        self.assertTrue(queue.verify_directory(self.dest, self.files))
        for name, expected in self.data.items():
            self.assertEqual((self.dest / name).read_bytes(), expected)


if __name__ == "__main__":
    unittest.main()
