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
        self.assertEqual(model_publish.DEFAULT_REPOSITORY_VOLUME_NAME, "爱国者1T")

    def test_ask_path_selects_and_persists_mounted_default_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            default_path = Path(temporary) / "模型"
            default_path.mkdir()
            config_path = Path(temporary) / "model-repository.path"
            with patch.object(
                model_publish, "resolve_default_repository_path",
                return_value=default_path,
            ):
                with patch.object(model_publish, "REPOSITORY_CONFIG", config_path):
                    with patch("builtins.input", side_effect=["1"]):
                        selected = model_publish.ask_path()
            self.assertEqual(selected, default_path)
            self.assertEqual(
                config_path.read_text(encoding="utf-8").strip(),
                str(default_path),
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

    def test_default_repository_mounts_external_volume_before_returning_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            mount_root = Path(temporary) / "爱国者1T"
            repository = mount_root / "模型"
            repository.mkdir(parents=True)
            volume_info = {
                "DeviceIdentifier": "disk4s2",
                "VolumeName": "爱国者1T",
                "MountPoint": None,
                "Internal": False,
            }
            mounted_info = dict(volume_info, MountPoint=str(mount_root))
            completed = __import__("subprocess").CompletedProcess(
                args=[], returncode=0, stdout=b"", stderr=b""
            )
            with patch.object(model_publish, "find_external_volume", return_value=volume_info):
                with patch.object(model_publish, "run_diskutil", return_value=completed) as mount:
                    with patch.object(model_publish, "diskutil_plist", return_value=mounted_info):
                        selected = model_publish.resolve_default_repository_path()
            self.assertEqual(selected, repository.resolve())
            mount.assert_called_once_with("mount", "disk4s2")

    def test_default_repository_uses_existing_mount_without_remounting(self):
        with tempfile.TemporaryDirectory() as temporary:
            mount_root = Path(temporary) / "爱国者1T"
            repository = mount_root / "模型"
            repository.mkdir(parents=True)
            volume_info = {
                "DeviceIdentifier": "disk4s2",
                "VolumeName": "爱国者1T",
                "MountPoint": str(mount_root),
                "Internal": False,
            }
            with patch.object(model_publish, "find_external_volume", return_value=volume_info):
                with patch.object(model_publish, "run_diskutil") as mount:
                    selected = model_publish.resolve_default_repository_path()
            self.assertEqual(selected, repository.resolve())
            mount.assert_not_called()

    def test_default_repository_reports_missing_model_folder_after_mount(self):
        with tempfile.TemporaryDirectory() as temporary:
            mount_root = Path(temporary) / "爱国者1T"
            mount_root.mkdir()
            volume_info = {
                "DeviceIdentifier": "disk4s2",
                "VolumeName": "爱国者1T",
                "MountPoint": str(mount_root),
                "Internal": False,
            }
            with patch.object(model_publish, "find_external_volume", return_value=volume_info):
                with self.assertRaisesRegex(RuntimeError, "模型仓库目录不存在"):
                    model_publish.resolve_default_repository_path()

    def test_volume_identifier_search_includes_apfs_volumes_and_exact_names(self):
        listing = {
            "AllDisksAndPartitions": [{
                "DeviceIdentifier": "disk4",
                "Partitions": [{
                    "DeviceIdentifier": "disk4s1",
                    "VolumeName": "EFI",
                }],
                "APFSVolumes": [
                    {"DeviceIdentifier": "disk5s1", "VolumeName": "爱国者1T"},
                    {"DeviceIdentifier": "disk5s2", "VolumeName": "爱国者1T Backup"},
                ],
            }]
        }
        self.assertEqual(
            model_publish.volume_identifiers_by_name(listing, "爱国者1T"),
            ["disk5s1"],
        )

    def test_find_external_volume_rejects_internal_volume(self):
        listing = {
            "AllDisksAndPartitions": [{
                "Partitions": [{
                    "DeviceIdentifier": "disk1s2",
                    "VolumeName": "爱国者1T",
                }]
            }]
        }
        internal_info = {
            "DeviceIdentifier": "disk1s2",
            "VolumeName": "爱国者1T",
            "Internal": True,
        }
        with patch.object(
            model_publish, "diskutil_plist",
            side_effect=[listing, internal_info],
        ):
            with self.assertRaisesRegex(RuntimeError, "外置磁盘"):
                model_publish.find_external_volume("爱国者1T")

    def test_show_repo_models_reports_permission_error_without_traceback(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import errno

        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary)
            denied = PermissionError(errno.EPERM, "Operation not permitted", str(repository))
            output = StringIO()
            with patch.object(Path, "iterdir", side_effect=denied):
                with redirect_stdout(output):
                    folders = model_publish.show_repo_models(repository)
            self.assertEqual(folders, [])
            message = output.getvalue()
            self.assertIn("macOS", message)
            self.assertIn("可移动宗卷", message)
            self.assertIn("完全磁盘访问权限", message)
            self.assertIn("chmod", message)

    def test_model_directories_propagates_permission_error_for_menu_handler(self):
        import errno

        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary)
            denied = PermissionError(errno.EPERM, "Operation not permitted", str(repository))
            with patch.object(Path, "iterdir", side_effect=denied):
                with self.assertRaises(PermissionError):
                    model_publish.model_directories(repository)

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
