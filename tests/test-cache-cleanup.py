import os
import io
import contextlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import cache_cleanup as cache


class CacheCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = patch.object(cache.Path, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(cache.common, "configured_path", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_xet_cleanup_retains_hub_token_and_symlink_target(self):
        home, hub, xet = cache.hf_paths()
        hub.mkdir(parents=True)
        xet.mkdir()
        (home / "token").write_text("secret")
        weights = hub / "weights"
        weights.write_bytes(b"keep")
        (xet / "link").symlink_to(weights)
        (xet / ".hidden").write_bytes(b"discard")
        (xet / "nested").mkdir()
        (xet / "nested" / "part").write_bytes(b"discard")
        with patch("builtins.input", return_value="n"):
            cache.hf_xet()
        self.assertTrue((xet / ".hidden").exists())
        with patch("builtins.input", return_value="y"), patch.object(cache, "idle"):
            cache.hf_xet()
        self.assertEqual(list(xet.iterdir()), [])
        self.assertEqual(weights.read_bytes(), b"keep")
        self.assertEqual((home / "token").read_text(), "secret")

    def test_cache_refuses_broad_path_symlink_and_model_repository(self):
        root = self.home / ".cache"
        root.mkdir()
        with self.assertRaises(ValueError):
            cache.safe_cache(root)
        model = root / "models"
        model.mkdir()
        with patch.object(cache.common, "configured_path", return_value=model):
            with self.assertRaises(ValueError):
                cache.safe_cache(model)
        alias = root / "alias"
        alias.symlink_to(model, target_is_directory=True)
        with self.assertRaises(ValueError):
            cache.safe_cache(alias)

    def test_clean_all_confirms_once_and_continues_after_failure(self):
        done = Mock(return_value="done")
        failed = Mock(side_effect=RuntimeError("busy"))
        partial = Mock(return_value="partial")
        missing = Mock()
        actions = [("first", done, None), ("second", failed, None),
                   ("third", missing, "missing-tool"), ("fourth", partial, None)]
        output = io.StringIO()
        with patch.object(cache, "batch_actions", return_value=actions), \
                patch.object(cache.shutil, "which", return_value=None), \
                patch("builtins.input", return_value="y") as confirm, \
                contextlib.redirect_stdout(output):
            cache.clean_all()
        confirm.assert_called_once()
        done.assert_called_once_with(confirmed=True)
        failed.assert_called_once_with(confirmed=True)
        missing.assert_not_called()
        partial.assert_called_once_with(confirmed=True)
        self.assertIn("[4/4] 100%", output.getvalue())
        self.assertIn("完成 1 · 跳过 1 · 部分完成 1 · 失败 1", output.getvalue())

    def test_clean_all_cancel_never_executes(self):
        action = Mock()
        with patch.object(cache, "batch_actions", return_value=[("test", action, None)]), \
                patch("builtins.input", return_value="n"):
            cache.clean_all()
        action.assert_not_called()

    def test_batch_excludes_model_weights_and_protects_hub(self):
        actions = [action for _, action, _ in cache.batch_actions()]
        self.assertNotIn(cache.hf_hub, actions)
        self.assertNotIn(cache.java_info, actions)
        self.assertIn(cache.easy_logs, actions)
        _, hub, _ = cache.hf_paths()
        hub.mkdir(parents=True)
        with self.assertRaises(ValueError):
            cache.safe_cache(hub)
        self.assertEqual(cache.safe_cache(hub, allow_hub=True), hub)

    def test_batch_xet_and_easy_logs_do_not_prompt_again(self):
        _, _, xet = cache.hf_paths()
        xet.mkdir(parents=True)
        (xet / "cache").write_bytes(b"discard")
        log = self.home / "agent.stdout.log"
        log.write_bytes(b"log")
        with patch.object(cache, "idle"), \
                patch.object(cache, "easy_log_paths", return_value=[log]), \
                patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            self.assertEqual(cache.hf_xet(confirmed=True), "done")
            self.assertEqual(cache.easy_logs(confirmed=True), "done")
        self.assertEqual(list(xet.iterdir()), [])
        self.assertEqual(log.read_bytes(), b"")

    def test_hf_environment_paths(self):
        with patch.dict(os.environ, {"HF_HOME": str(self.home / ".cache/hf"),
                                     "HF_HUB_CACHE": str(self.home / ".cache/model-hub")}):
            home, hub, xet = cache.hf_paths()
        self.assertEqual(home, self.home / ".cache/hf")
        self.assertEqual(hub, self.home / ".cache/model-hub")
        self.assertEqual(xet, home / "xet")

    def test_easy_log_truncate_preserves_inode(self):
        path = self.home / "agent.stdout.log"
        path.write_bytes(b"log history")
        identity = cache.log_identity(path)
        cache.clear_log(path, identity)
        self.assertEqual(cache.log_identity(path), identity)
        self.assertEqual(path.read_bytes(), b"")

    def test_easy_logs_refuse_symlink_and_hardlink(self):
        target = self.home / "identity.json"
        target.write_bytes(b"keep")
        log = self.home / "agent.stderr.log"
        log.symlink_to(target)
        with self.assertRaises(ValueError):
            cache.log_identity(log)
        log.unlink()
        os.link(target, log)
        with self.assertRaises(ValueError):
            cache.log_identity(log)
        self.assertEqual(target.read_bytes(), b"keep")

    def test_easy_logs_cancel_and_busy_deploy_log(self):
        agent = self.home / "agent.stdout.log"
        deploy = self.home / "easyhostagent-macos-lifecycle.log"
        agent.write_bytes(b"agent")
        deploy.write_bytes(b"deploy")
        with patch.object(cache, "easy_log_paths", return_value=[agent, deploy]), \
                patch("builtins.input", side_effect=["a", "n"]):
            cache.easy_logs()
        self.assertEqual(agent.read_bytes(), b"agent")
        with patch.object(cache, "easy_log_paths", return_value=[agent, deploy]), \
                patch("builtins.input", side_effect=["a", "y"]), \
                patch.object(cache.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "p123", "")):
            cache.easy_logs()
        self.assertEqual(agent.read_bytes(), b"")
        self.assertEqual(deploy.read_bytes(), b"deploy")


if __name__ == "__main__":
    unittest.main(verbosity=2)
