"""Offline regression tests for DFlash2 dependency discovery and download layout."""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import splash_dependencies as deps
import model_download_queue as queue
import model_repository as common


def checkpoint(path, sharded=False):
    path.mkdir(parents=True, exist_ok=True)
    (path / "config.json").write_text('{"architectures":["DFlash2Model"]}')
    if sharded:
        (path / "model.safetensors.index.json").write_text(json.dumps({
            "weight_map": {"a": "model-00001-of-00002.safetensors",
                           "b": "model-00002-of-00002.safetensors"}}))
        for n in (1, 2):
            (path / f"model-{n:05d}-of-00002.safetensors").write_bytes(b"dummy")
    else:
        (path / "model.safetensors").write_bytes(b"dummy")
    return path


class DraftTests(unittest.TestCase):
    def test_manifest_pins_only_splash_checkpoint_files(self):
        files = [{"rfilename": n, "size": 5} for n in (
            "config.json", "model.safetensors", "mask_embedding.safetensors",
            "draft.gguf", "README.md", "model.py", "extra/model.safetensors")]
        self.assertEqual([f["name"] for f in deps.draft_manifest(files)],
                         ["config.json", "model.safetensors", "mask_embedding.safetensors"])
        shards = [{"rfilename": n, "size": 5} for n in (
            "config.json", "model.safetensors.index.json",
            "model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors")]
        self.assertEqual(len(deps.draft_manifest(shards)), 4)
        with self.assertRaises(ValueError):
            deps.draft_manifest(shards[:-1])

    def test_missing_repo_only_uses_engine_error_not_target_name(self):
        repo = "meta-models/Muse-Glimmer-1.5-30B-assistant"
        result = {"error": f"cannot prepare local: cannot resolve {repo}: no draft was given, and preparing local files asks no Hub"}
        self.assertEqual(deps.missing_repo(result), repo)
        self.assertEqual(deps.missing_repo({"error": "cannot resolve other/model: missing tokenizer"}), "")

    def test_local_checkpoint_requires_all_shards(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = checkpoint(Path(tmp) / "draft", True)
            self.assertEqual(len(deps.checkpoint_files(d)), 4)
            (d / "model-00002-of-00002.safetensors").unlink()
            with self.assertRaises(ValueError):
                deps.checkpoint_files(d)

    def test_queue_layout_compatible_with_existing_workers_and_excluded_from_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rev = "a" * 40
            task = {"repo": "meta-models/assistant", "quant": "DRAFT-" + rev, "kind": "draft"}
            path = checkpoint(queue.target(root, task))
            self.assertEqual(path, root / "meta-models/assistant" / ("DRAFT-" + rev))
            self.assertTrue(deps.looks_like_draft(path))
            pub = common.repository_module()
            self.assertEqual(pub.scan_targets(root), [])
            self.assertEqual(pub.child_directories(path.parent), [])
            self.assertEqual(pub.model_directories(root), [])
            self.assertEqual(deps.available_drafts(root), [path])
            # Old workers dynamically import the new publishing module.
            stage = checkpoint(root / ".ttytools-downloads" / "task")
            self.assertFalse(pub.check_model_folder(stage))
            (stage / "model.safetensors").unlink()
            self.assertTrue(pub.check_model_folder(stage))

    def test_shared_external_draft_copied_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / "local"
            external = root / "external"
            repo = "new-org/new-model-assistant"
            original = checkpoint(external / repo / ("DRAFT-" + "b" * 40))
            self.assertEqual(list(deps.managed_candidates(repo, local, external)), [(original, True)])
            copied = deps.copy_external_draft(original, local, repo)
            self.assertEqual(copied, local / ".drafts" / repo / original.name)
            self.assertEqual(deps.copy_external_draft(original, local, repo), copied)
            self.assertEqual(next(deps.managed_candidates(repo, local, external)), (copied, False))

    def test_image_components_and_partial_downloads_are_never_drafts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = checkpoint(root / "Image/text_encoders" / ("DRAFT-" + "a" * 40))
            stage = checkpoint(root / ".ttytools-downloads/task")
            self.assertEqual(deps.available_drafts(root), [])
            self.assertEqual(list(deps.managed_candidates("Image/text_encoders", root, None)), [])
            with patch.object(deps, "splash_runtime") as runtime:
                for path in (stage, image):
                    self.assertFalse(deps.preflight("target", path)["ok"])
                    self.assertFalse(deps.preflight(path)["ok"])
                runtime.assert_not_called()

    def test_resolve_uses_cache_or_engine_selected_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = "arbitrary/unseen-assistant"
            draft = checkpoint(root / ".drafts" / repo / ("DRAFT-" + "c" * 40))
            with patch.object(deps, "binding_for", return_value=""), \
                 patch.object(deps, "preflight", return_value={"ok": True}) as preflight:
                self.assertEqual(deps.resolve("target"), "")
                preflight.assert_called_once()
            missing = {"ok": False, "error": f"cannot resolve {repo}: no draft was given"}
            with patch.object(deps, "binding_for", return_value=""), \
                 patch.object(deps, "configured_roots", return_value=(root, None)), \
                 patch.object(deps, "preflight", side_effect=[missing, {"ok": True}]) as preflight:
                self.assertEqual(deps.resolve("target"), str(draft))
                self.assertEqual(preflight.call_args.args[1], draft)
            with patch.object(deps, "binding_for", return_value=""), \
                 patch.object(deps, "preflight", return_value={"ok": False, "error": "incompatible"}):
                self.assertIsNone(deps.resolve("target", str(draft), explicit=True))

    def test_prepare_uses_installed_python_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "install").mkdir()
            (root / "install/local.py").write_text(
                'class ModelError(Exception): pass\n'
                'def prepare_local_model(target, *, draft, mmproj, language_only):\n'
                '    assert target == "target" and draft is None and mmproj is None and language_only\n'
                '    raise ModelError("cannot resolve org/new-assistant: no draft was given")\n')
            with patch.object(deps, "splash_runtime", return_value=(root, Path(sys.executable))):
                result = deps.preflight("target", text_only=True)
            self.assertEqual(deps.missing_repo(result), "org/new-assistant")

    def test_launcher_preflights_before_stopping_or_keychain_and_no_hardcoded_qwen(self):
        script = (ROOT / "start-splash.sh").read_text()
        point = script.index('python3 "$SCRIPT_DIR/lib/splash_dependencies.py"')
        self.assertLess(point, script.index("# 3) API key:"))
        self.assertLess(point, script.index('--stop --port "$PORT"'))
        self.assertNotIn("splash_process.stop_splash()", script)
        self.assertNotIn("RadixArk/Qwen4-35B-A3B-Dflash2", script)
        self.assertIn('--draft-model "$DRAFT_DIR"', script)


if __name__ == "__main__":
    unittest.main()
