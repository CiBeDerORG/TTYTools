"""Offline inspection and confirmation tests for the external image component library."""
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import image_library as library


def component(role, name, files=None):
    entries = []
    for filename, data in (files or {name: b"model"}).items():
        git = filename.endswith(".json")
        entries.append({
            "name": filename, "size": len(data),
            "remote": f"{role}/{name}/{filename}" if files else f"{role}/{name}",
            "sha256": "" if git else hashlib.sha256(data).hexdigest(),
            "git_blob": hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() if git else "",
        })
    return dict(repo="org/model", revision="a" * 40, version="", role=role, name=name,
                format="Diffusers" if files else "ComfyUI", files=entries)


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.image = self.root / "Image"
        self.shared = component("vae", "vae.safetensors")

    def write_record(self, name, *items):
        path = self.image / "manifests" / (name + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(schema=1, title=name, components=items)))
        return path

    def show(self, hashes=False):
        with redirect_stdout(StringIO()) as buf:
            library.show_library(self.root, hashes)
        return buf.getvalue()

    def test_empty_library_never_creates_files(self):
        self.assertIn("暂无记录", self.show())
        self.assertFalse(self.image.exists())

    def test_references_missing_untracked_and_hash_check(self):
        self.write_record("base", self.shared)
        self.write_record("turbo", self.shared, component("loras", "turbo.safetensors"))
        vae = self.image / "vae/vae.safetensors"
        vae.parent.mkdir()
        vae.write_bytes(b"model")
        (vae.parent / "old.safetensors").write_bytes(b"old")
        with patch.object(library.hf, "verify_file", wraps=library.hf.verify_file) as verify:
            output = self.show()
            verify.assert_not_called()
            self.assertIn("文件齐全 1/1", output)
            self.assertIn("未完成或异常 1/2", output)
            self.assertIn("引用 2 次", output)
            self.assertIn("引用 0 次", output)
            self.assertIn("去重后文件大小 8.0 B", output)
            self.assertIn("哈希通过 1/1", self.show(True))
            verify.assert_called_once()
        vae.write_bytes(b"wrong")
        self.assertIn("哈希不符", self.show(True))
        self.assertEqual(vae.read_bytes(), b"wrong")
        vae.write_bytes(b"x")
        self.assertIn("大小不符", self.show())

    def test_partial_multi_file_component_and_git_blob(self):
        files = {"model.safetensors": b"encoder", "config.json": b"{}"}
        folder = self.image / "text_encoders/v2"
        folder.mkdir(parents=True)
        self.write_record("v2", component("text_encoders", "v2", files))
        (folder / "config.json").write_bytes(b"{}")
        self.assertIn("未完成，缺少 1 个文件", self.show())
        (folder / "model.safetensors").write_bytes(b"encoder")
        self.assertIn("哈希通过 2/2", self.show(True))
        (folder / "config.json").write_bytes(b"[]")
        self.assertIn("哈希不符：config.json", self.show(True))

    def test_bad_records_and_symlinks_are_not_followed(self):
        self.write_record("broken", dict(self.shared, name="../other"))
        self.write_record("linked", self.shared)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "vae.safetensors").write_bytes(b"model")
        (self.image / "vae").symlink_to(outside)
        (self.image / "manifests/link.json").symlink_to(outside / "vae.safetensors")
        with patch.object(library.hf, "verify_file") as verify:
            output = self.show(True)
            verify.assert_not_called()
        self.assertEqual(output.count("已跳过异常组合记录"), 3)
        self.assertIn("去重后文件大小 0.0 B", output)

    def test_conflicting_records_cannot_silently_replace_hashes(self):
        self.write_record("one", self.shared)
        self.write_record("two", component("vae", "vae.safetensors", {"vae.safetensors": b"model2"}))
        self.assertIn("文件信息冲突", self.show())

    def test_repair_requires_confirmation_even_for_existing_pending_task(self):
        self.write_record("first", self.shared)
        identity = {"uuid": "external", "relative": "models"}
        plan = dict(tasks=1, statuses=["复用任务"], reserved=0, free=100, missing=0)
        for action in ("", "y"):
            with self.subTest(action=action), redirect_stdout(StringIO()), \
                    patch.object(library.queue, "repository_identity", return_value=identity), \
                    patch.object(library.queue, "mounted_repository", return_value=self.root), \
                    patch.object(library.queue, "settings", return_value={"endpoint": library.hf.OFFICIAL}), \
                    patch.object(library.queue, "service_start") as start, \
                    patch.object(library.images, "preview", return_value=plan), \
                    patch.object(library.images, "enqueue_bundle", return_value=["id"]) as enqueue, \
                    patch.object(library.shutil, "which", return_value="aria2c"), \
                    patch("builtins.input", side_effect=["2", "1", action]):
                library.library_menu()
                if action == "y":
                    enqueue.assert_called_once_with(self.root, identity, "first", [self.shared], library.hf.OFFICIAL)
                    start.assert_called_once()
                else:
                    enqueue.assert_not_called()
                    start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
