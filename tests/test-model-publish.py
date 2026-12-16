#!/usr/bin/env python3
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "lib" / "model-publish.py"
SPEC = importlib.util.spec_from_file_location("model_publish", MODULE_PATH)
model_publish = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(model_publish)


class ModelPublishTests(unittest.TestCase):
    def test_repository_default_path_is_the_external_model_disk_location(self):
        self.assertEqual(
            model_publish.DEFAULT_REPOSITORY_PATH,
            Path("/Volumes/爱国者1T/模型"),
        )

    def test_ask_path_selects_and_persists_default_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            default_path = Path(temporary) / "模型"
            default_path.mkdir()
            config_path = Path(temporary) / "model-repository.path"
            with patch.object(model_publish, "DEFAULT_REPOSITORY_PATH", default_path):
                with patch.object(model_publish, "REPOSITORY_CONFIG", config_path):
                    with patch("builtins.input", side_effect=["1"]):
                        selected = model_publish.ask_path()
            self.assertEqual(selected, default_path.resolve())
            self.assertEqual(
                config_path.read_text(encoding="utf-8").strip(),
                str(default_path.resolve()),
            )

    def test_ask_path_custom_option_preserves_custom_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            custom_path = Path(temporary) / "MyModels"
            custom_path.mkdir()
            config_path = Path(temporary) / "model-repository.path"
            with patch.object(model_publish, "REPOSITORY_CONFIG", config_path):
                with patch("builtins.input", side_effect=["2", str(custom_path), "y"]):
                    selected = model_publish.ask_path()
            self.assertEqual(selected, custom_path.resolve())
            self.assertEqual(
                config_path.read_text(encoding="utf-8").strip(),
                str(custom_path.resolve()),
            )

    def test_ask_path_does_not_save_missing_default_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            config_path = Path(temporary) / "model-repository.path"
            missing_default = Path(temporary) / "external-drive-not-mounted" / "模型"
            with patch.object(model_publish, "DEFAULT_REPOSITORY_PATH", missing_default):
                with patch.object(model_publish, "REPOSITORY_CONFIG", config_path):
                    with patch("builtins.input", side_effect=["1"]):
                        selected = model_publish.ask_path()
            self.assertIsNone(selected)
            self.assertFalse(config_path.exists())

    def test_gguf_identity_keeps_quantization_and_removes_split_suffix(self):
        name, quant = model_publish.gguf_identity(
            "Qwen4-35B-A3B-GGUF-UD-Q8_K_XL-00001-of-00002.gguf"
        )
        self.assertEqual(name, "Qwen4-35B-A3B")
        self.assertEqual(quant, "UD-Q8_K_XL")

    def test_scan_groups_split_shards_and_separates_quantizations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "Qwen4-35B-A3B"
            for quant in ("UD-Q4_K_M", "UD-Q8_K_XL"):
                directory = root / quant
                directory.mkdir(parents=True)
                for shard in (1, 2):
                    filename = (
                        f"Qwen4-35B-A3B-{quant}-{shard:05d}-of-00002.gguf"
                    )
                    (directory / filename).write_bytes(b"weights")
            targets = model_publish.scan_targets(root)
            self.assertEqual(len(targets), 2)
            self.assertEqual(
                {target["variant"] for target in targets},
                {"UD-Q4_K_M", "UD-Q8_K_XL"},
            )
            self.assertTrue(all(len(target["files"]) == 2 for target in targets))

    def test_quantization_folder_supplies_missing_gguf_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "Qwen4-35B-A3B-GGUF" / "UD-Q8_K_XL"
            root.mkdir(parents=True)
            (root / "model-00001-of-00002.gguf").write_bytes(b"weights")
            (root / "model-00002-of-00002.gguf").write_bytes(b"weights")
            targets = model_publish.scan_targets(root.parent)
            self.assertEqual(len(targets), 1)
            self.assertEqual(targets[0]["model_name"], "Qwen4-35B-A3B")
            self.assertEqual(targets[0]["variant"], "UD-Q8_K_XL")

    def test_scan_detects_mlx_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "Example-MLX"
            root.mkdir()
            (root / "config.json").write_text(
                json.dumps({"_name_or_path": "org/Example-MLX"}),
                encoding="utf-8",
            )
            (root / "model.safetensors").write_bytes(b"weights")
            targets = model_publish.scan_targets(root)
            self.assertEqual(len(targets), 1)
            self.assertEqual(targets[0]["kind"], "MLX")
            self.assertEqual(targets[0]["model_name"], "Example-MLX")

    def test_copy_source_rejects_symlinks_outside_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            repository = base / "repository"
            repository.mkdir()
            outside = base / "outside.safetensors"
            outside.write_bytes(b"not part of repository")
            (repository / "weights.safetensors").symlink_to(outside)
            with self.assertRaises(ValueError):
                model_publish.validate_copy_source(repository)

    def test_integrity_check_reports_missing_gguf_shard(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "Broken-Model"
            root.mkdir()
            (root / "Broken-Model-UD-Q4_K_M-00001-of-00002.gguf").write_bytes(
                b"weights"
            )
            issues = model_publish.check_model_folder(root)
            self.assertTrue(any("缺少 00002" in issue for issue in issues))


if __name__ == "__main__":
    unittest.main(verbosity=2)
