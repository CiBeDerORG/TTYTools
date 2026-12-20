import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "lib" / "disk-analysis.py"
sys.path.insert(0, str(MODULE_PATH.parent))
spec = importlib.util.spec_from_file_location("disk_analysis", MODULE_PATH)
disk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(disk)


class DiskAnalysisTests(unittest.TestCase):
    def test_scan_arguments_enable_confirmed_delete_and_disable_shell(self):
        with tempfile.TemporaryDirectory(prefix="model space ") as tmp:
            path = Path(tmp).resolve()
            help_output = subprocess.CompletedProcess([], 0, "--threads NUM", "")
            with patch.object(disk.subprocess, "run", return_value=help_output):
                command = disk.scan_command("/usr/local/bin/ncdu", path)
                self.assertEqual(command, ["/usr/local/bin/ncdu", "--ignore-config", "-x",
                                           "--enable-delete", "--confirm-delete", "--disable-shell", "-t", "8", str(path)])
                self.assertEqual(disk.scan_command("/usr/local/bin/ncdu", path, elevated=True),
                                 ["/usr/bin/sudo", *command])

    def test_older_ncdu_omits_thread_option(self):
        with patch.object(disk.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ncdu 1.x", "")):
            self.assertEqual(disk.ncdu_options("ncdu"), ["--ignore-config", "-x", "--enable-delete", "--confirm-delete", "--disable-shell"])

    def test_external_mounts_exclude_internal_stale_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            external, internal, stale = [root / name for name in ("SSD 1", "Internal", "Stale")]
            for path in (external, internal, stale):
                path.mkdir()
            (root / "alias").symlink_to(external, target_is_directory=True)
            repo = Mock()
            repo.diskutil_plist.side_effect = lambda *args: {
                "MountPoint": args[-1], "Internal": args[-1] == str(internal)}
            repo.volume_is_external.side_effect = lambda info: not info["Internal"]
            with patch.object(disk.os.path, "ismount", side_effect=lambda p: p in (external, internal)):
                self.assertEqual(disk.external_volumes(repo, root), [external])

    def test_cancel_and_relative_directory(self):
        with patch("builtins.input", return_value=""):
            self.assertIsNone(disk.custom_directory())
            self.assertFalse(disk.confirm("安装"))
        with patch("builtins.input", return_value="relative/path"):
            with self.assertRaises(ValueError):
                disk.custom_directory()

    def test_trash_cleanup_preserves_directory_and_symlink_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            trash = root / ".Trash"
            trash.mkdir()
            original = root / "model.gguf"
            original.write_bytes(b"keep")
            (trash / "link").symlink_to(original)
            (trash / "old-model").mkdir()
            (trash / "old-model" / "weights").write_bytes(b"discard")
            (trash / ".hidden").write_bytes(b"discard")
            with patch.object(disk, "trash_directory", return_value=trash), \
                    patch.object(disk.common, "configured_path", return_value=None), \
                    patch("builtins.input", return_value="n"):
                disk.clean_trash()
                self.assertTrue((trash / ".hidden").exists())
            with patch.object(disk, "trash_directory", return_value=trash), \
                    patch.object(disk.common, "configured_path", return_value=None), \
                    patch("builtins.input", return_value="y"):
                disk.clean_trash()
            self.assertTrue(trash.is_dir())
            self.assertEqual(list(trash.iterdir()), [])
            self.assertEqual(original.read_bytes(), b"keep")

    def test_trash_refuses_symlink_and_configured_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            original = root / "repository"
            original.mkdir()
            (original / "weights").write_bytes(b"keep")
            trash = root / ".Trash"
            trash.symlink_to(original, target_is_directory=True)
            with patch.object(disk, "trash_directory", return_value=trash):
                with self.assertRaises(ValueError):
                    disk.clean_trash()
            self.assertTrue((original / "weights").exists())
            trash.unlink()
            trash.mkdir()
            (trash / "models").mkdir()
            with patch.object(disk, "trash_directory", return_value=trash), \
                    patch.object(disk.common, "configured_path", return_value=trash / "models"):
                with self.assertRaises(ValueError):
                    disk.clean_trash()
            self.assertTrue((trash / "models").exists())

    def test_trash_menu_does_not_require_ncdu(self):
        with patch.object(disk.sys, "platform", "darwin"), \
                patch.object(disk.common, "repository_module"), \
                patch.object(disk, "ensure_ncdu") as install, \
                patch.object(disk, "clean_trash") as clean, \
                patch("builtins.input", side_effect=["9", "", "0"]):
            self.assertEqual(disk.menu(), 0)
            clean.assert_called_once()
            install.assert_not_called()

    def test_menu_reuses_repository_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            repo = Mock()
            repo.local_models_dir.return_value = path
            repo.active_repository.return_value = path
            repo.splash_cache_dir.return_value = path
            with patch.object(disk.sys, "platform", "darwin"), \
                    patch.object(disk.common, "repository_module", return_value=repo), \
                    patch.object(disk, "ensure_ncdu", return_value="/opt/homebrew/bin/ncdu"), \
                    patch.object(disk, "scan") as scan, \
                    patch("builtins.input", side_effect=["3", "4", "5", "0"]):
                self.assertEqual(disk.menu(), 0)
            self.assertEqual(scan.call_count, 3)
            repo.local_models_dir.assert_called_once()
            repo.active_repository.assert_called_once()
            repo.splash_cache_dir.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
