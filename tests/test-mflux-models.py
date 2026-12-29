import importlib.util
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))
import mflux_models as models
import model_download_queue as queue
import model_repository as common


def snapshot(root, slug="flux2-klein-9b", precision="q8"):
    folder = root / "mflux-community" / f"{slug}-mflux-{precision}" / f"IMAGE-{precision.upper()}"
    for role in ("transformer", "vae", "text_encoder"):
        component = folder / role
        component.mkdir(parents=True)
        (component / "0.safetensors").write_bytes(b"weights")
        (component / "model.safetensors.index.json").write_text('{"weight_map":{"layer":"0.safetensors"}}')
    tokenizer = "processor" if slug.startswith("qwen") else (
        "text_encoder" if slug.startswith("flux-3") else "tokenizer")
    (folder / tokenizer).mkdir(exist_ok=True)
    (folder / tokenizer / "tokenizer.json").write_text("{}")
    return folder


class MfluxModelsTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.local = self.temp / "内置 models"
        self.external = self.temp / "disk 1" / "models"
        stack.enter_context(patch.object(common, "LOCAL_MODELS_CONFIG", self.temp / "local.path"))
        stack.enter_context(patch.object(common, "DEFAULT_LOCAL_MODELS", self.local))
        stack.enter_context(patch.object(common, "REPOSITORY_CONFIG", self.temp / "repo.path"))
        common.REPOSITORY_CONFIG.write_text(str(self.external), encoding="utf-8")

    def test_download_menu_and_all_30_snapshots_use_the_same_ids(self):
        spec = importlib.util.spec_from_file_location("menu", LIB / "model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        self.assertIs(menu.IMAGE_MODELS, models.IMAGE_MODELS)
        self.assertIs(menu.IMAGE_PRECISIONS, models.IMAGE_PRECISIONS)
        self.assertEqual(menu.IMAGE_PRECISIONS, ("q3", "q4", "q5", "q6", "q8", "bf16"))
        cli = [
            ("flux2-klein-4b", "flux2", "q8"), ("flux2-klein-9b", "flux2", "q6"),
            ("flux3-image-klein", "flux3", "q8"), ("qwen-image-2.1", "qwen-2.1", "q6"),
            ("qwen-image-2.1-turbo", "qwen-2.1", "q6"),
        ]
        self.assertEqual(len(menu.IMAGE_MODELS), len(cli))
        expected = []
        for (title, slug, default), (base, command, recommended) in zip(menu.IMAGE_MODELS, cli):
            self.assertEqual(default, recommended)
            for precision in menu.IMAGE_PRECISIONS:
                folder = snapshot(self.local, slug, precision)
                expected.append({
                    "id": folder.parent.name, "label": f"{title} · {precision.upper()} · 内置",
                    "base": base, "path": str(folder), "command": "mflux-generate-" + command,
                })
        self.assertEqual(models.list_models(), expected)
        publish = common.repository_module()
        rows = publish.available_quantizations(self.local, None, visual=True)
        self.assertEqual({str(row[1]) for row in rows}, {model["path"] for model in expected})
        self.assertEqual(publish.available_quantizations(self.local, None), [])

    def test_prefer_valid_local_copy_and_fall_back_to_external(self):
        custom = self.temp / "another path"
        common.LOCAL_MODELS_CONFIG.write_text(str(custom), encoding="utf-8")
        local = snapshot(custom)
        external = snapshot(self.external)
        row, = models.list_models()
        self.assertEqual(row["id"], "flux2-klein-9b-mflux-q8")
        self.assertEqual(row["path"], str(local))
        (local / "transformer/0.safetensors").unlink()
        row, = models.list_models()
        self.assertIn("外置", row["label"])
        self.assertEqual(row["path"], str(external))

    def test_skip_unknown_wrong_precision_incomplete_staging_and_component_library(self):
        snapshot(self.local, "unsupported")
        snapshot(self.local, precision="q7")
        snapshot(self.local / ".ttytools-downloads")
        snapshot(self.local / "Image")
        wrong = snapshot(self.local, precision="bf16")
        wrong.rename(wrong.with_name("IMAGE-Q8"))
        (snapshot(self.local, precision="q3") / "transformer").rename(self.temp / "transformer")
        (snapshot(self.local, precision="q4") / "tokenizer/tokenizer.json").unlink()
        (snapshot(self.local, precision="q5") / "vae/0.safetensors.aria2").write_bytes(b"incomplete")
        (snapshot(self.local, precision="q6") / "text_encoder/0.safetensors").write_bytes(b"")
        (snapshot(self.local) / "vae/model.safetensors.index.json").write_text(
            '{"weight_map":{"x":"missing.safetensors"}}')
        self.assertEqual(models.list_models(), [])
        self.assertEqual(common.repository_module().available_quantizations(self.local, None, visual=True), [])

    def test_publish_language_and_visual_models_separately_without_external_disk(self):
        import mflux_menu

        publish = common.repository_module()
        folder = snapshot(self.local)
        lang = self.local / "owner/chat/Q4_K_M"
        lang.mkdir(parents=True)
        (lang / "chat-Q4_K_M.gguf").write_bytes(b"weights")
        with patch.object(publish, "launch_model") as splash, patch.object(mflux_menu, "start") as start, \
                patch.object(mflux_menu, "request", return_value={"models": models.list_models()}) as request, \
                patch("builtins.input", side_effect=["1", "1", "", "2", "1", "n", "", "0"]):
            publish.publishing_menu(self.temp / "launcher")
        splash.assert_called_once()
        self.assertEqual(splash.call_args.args[0]["path"], str(lang))
        start.assert_called_once_with()
        request.assert_called_once_with("/models")
        self.assertTrue(folder.is_dir())

    def test_publish_repairs_incomplete_local_snapshot_before_starting_service(self):
        import mflux_menu

        publish = common.repository_module()
        local = snapshot(self.local)
        external = snapshot(self.external)
        (local / "vae/0.safetensors").unlink()
        with patch.object(publish, "process_uses_path", return_value=False), \
                patch.object(mflux_menu, "current_token", return_value=None), \
                patch.object(mflux_menu, "publish") as start, patch("builtins.input", side_effect=["1", "1"]):
            publish.publish_model(self.temp / "launcher", visual=True)
        self.assertTrue(publish.is_loaded(external, local))
        start.assert_called_once_with(local)

    def test_reject_ancestor_and_component_symlinks(self):
        folder = snapshot(self.temp / "unmanaged")
        self.local.mkdir()
        (self.local / "mflux-community").symlink_to(folder.parents[1], target_is_directory=True)
        tensor = snapshot(self.external) / "vae/0.safetensors"
        tensor.unlink()
        tensor.symlink_to(folder / "vae/0.safetensors")
        self.assertEqual(models.list_models(), [])

    def test_uses_only_saved_uuid_and_never_requests_a_mount(self):
        external = snapshot(self.external)
        local = snapshot(self.local, precision="q6")
        saved = "/Volumes/disk/models"
        common.REPOSITORY_CONFIG.write_text(saved)
        identity = {"saved_path": saved, "uuid": "saved-uuid", "relative": "models"}
        metadata = common.REPOSITORY_CONFIG.with_suffix(".volume.json")
        with patch.object(queue, "publish_module") as publish, patch("os.path.ismount", return_value=True):
            pub = publish.return_value
            for invalid in (None, "{", "[]", json.dumps(dict(identity, relative="elsewhere"))):
                if invalid is not None:
                    metadata.write_text(invalid)
                self.assertEqual([m["path"] for m in models.list_models()], [str(local)])
            publish.assert_not_called()
            metadata.write_text(json.dumps(identity))
            pub.volume_is_external.return_value = True
            for info in ({"VolumeUUID": "wrong", "MountPoint": str(self.external.parent)},
                         {"VolumeUUID": "saved-uuid", "DeviceIdentifier": "disk2s1"}):
                pub.diskutil_plist.return_value = info
                self.assertEqual([m["path"] for m in models.list_models()], [str(local)])
            pub.diskutil_plist.return_value = {"VolumeUUID": "saved-uuid", "MountPoint": str(self.external.parent)}
            self.assertEqual([m["path"] for m in models.list_models()], [str(local), str(external)])
            pub.diskutil_plist.assert_called_with("info", "-plist", "saved-uuid")
            pub.run_diskutil.assert_not_called()


if __name__ == "__main__":
    unittest.main()
