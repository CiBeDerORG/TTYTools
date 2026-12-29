import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import comfy_runtime as runtime
import model_repository as common


class ComfyRuntimeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tmp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        root = self.tmp / "Comfy 环境"
        stack.enter_context(patch.multiple(
            runtime, ROOT=root, SOURCE=root / "ComfyUI", PYTHON=root / "venv/bin/python",
            OUTPUT_DIR=self.tmp / "output", INPUT_DIR=self.tmp / "input"))
        self.local = self.tmp / "内置 #1"
        stack.enter_context(patch.multiple(
            common, LOCAL_MODELS_CONFIG=self.tmp / "local", DEFAULT_LOCAL_MODELS=self.local,
            REPOSITORY_CONFIG=self.tmp / "repo.path"))
        self.run = stack.enter_context(patch.object(runtime.subprocess, "run"))
        self.fetch = stack.enter_context(patch.object(runtime, "urlopen"))
        self.fetch.return_value = io.BytesIO(b'{"tag_name":"v0.50.0"}')
        stack.enter_context(patch.object(runtime.shutil, "which", return_value="/opt/homebrew/bin/uv"))
        self.answer = stack.enter_context(patch("builtins.input", return_value="y"))

    def installed(self):
        runtime.SOURCE.mkdir(parents=True)
        (runtime.SOURCE / "main.py").touch()
        runtime.PYTHON.parent.mkdir(parents=True)
        runtime.PYTHON.touch(mode=0o700)
        (runtime.ROOT / "venv/pyvenv.cfg").touch()

    def test_cancel_or_invalid_release_does_not_create_or_execute(self):
        self.answer.return_value = ""
        runtime.install()
        self.fetch.assert_not_called()
        self.answer.return_value = "y"
        for response in (b'{"tag_name":"v0.50.0","prerelease":true}', b'{"tag_name":"--invalid"}'):
            self.fetch.return_value = io.BytesIO(response)
            with self.assertRaises(RuntimeError):
                runtime.install()
        self.run.assert_not_called()
        self.assertFalse(runtime.ROOT.exists())

    def test_clean_install_uses_official_tag_and_isolated_uv(self):
        runtime.install()
        clone, venv, pip = [call.args[0] for call in self.run.call_args_list]
        self.assertEqual(clone[-4:], ["--branch", "v0.50.0", "https://github.com/Comfy-Org/ComfyUI.git",
                                      str(runtime.SOURCE)])
        self.assertEqual(venv[1:], ["venv", "--python", "3.12", str(runtime.ROOT / "venv")])
        self.assertEqual(pip[1:5], ["pip", "install", "--python", str(runtime.PYTHON)])
        self.assertEqual(pip[-2:], ["-r", str(runtime.SOURCE / "requirements.txt")])

    def test_upgrade_refuses_foreign_or_edited_checkout_and_protects_ignored_files(self):
        self.installed()
        (runtime.SOURCE / ".git").mkdir()
        for result in (["other"], [runtime.REPO, "main"], [runtime.REPO, "", " M main.py"]):
            with patch.object(runtime, "_git", side_effect=result), self.assertRaises(RuntimeError):
                runtime.install()
        self.fetch.assert_not_called()
        with patch.object(runtime, "_git", side_effect=[runtime.REPO, "", "", "v0.49.0", "", ""]) as git:
            runtime.install()
        git.assert_called_with("checkout", "--detach", "--no-overwrite-ignore", "refs/tags/v0.50.0")
        self.assertEqual(self.run.call_count, 1)

    def test_command_requires_install_and_listens_on_all_ipv4_interfaces(self):
        with self.assertRaises(RuntimeError):
            runtime.command(8188)
        self.installed()
        self.assertEqual(runtime.command(8188), [
            str(runtime.PYTHON), str(runtime.SOURCE / "main.py"), "--listen", "0.0.0.0", "--port", "8188",
            "--disable-auto-launch", "--cache-none", "--output-directory", str(runtime.OUTPUT_DIR),
            "--input-directory", str(runtime.INPUT_DIR)])
        self.assertTrue(runtime.INPUT_DIR.is_dir() and runtime.OUTPUT_DIR.is_dir())
        self.run.assert_not_called()

    def test_only_safe_component_directories_and_verified_external_roots(self):
        self.installed()
        for role in (*runtime.ROLES, "workflows", "processor", "manifests"):
            (self.local / "Image" / role).mkdir(parents=True)
        (self.local / "Image/loras/alias").symlink_to(self.tmp, target_is_directory=True)
        external = self.tmp / "disk" / "models"
        (external / "Image/vae").mkdir(parents=True)
        common.REPOSITORY_CONFIG.write_text("/Volumes/disc/models")
        common.REPOSITORY_CONFIG.with_suffix(".volume.json").write_text(json.dumps(
            {"saved_path": "/Volumes/disc/models", "relative": "models", "uuid": "abc"}))
        with patch("model_download_queue.mounted_repository", side_effect=[external, RuntimeError("wrong UUID")]) as mount:
            args = runtime.command(8188)
            self.assertFalse(mount.call_args.kwargs["mount_if_needed"])
            path = Path(args[args.index("--extra-model-paths-config") + 1])
            config = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(config["ttytools_内置"], {
                role: str(self.local / "Image" / role) for role in runtime.ROLES if role != "loras"})
            self.assertEqual(config["ttytools_外置"], {"vae": str(external / "Image/vae")})
            runtime.command(8188)
            self.assertNotIn("ttytools_外置", json.loads(path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
