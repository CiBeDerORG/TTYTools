"""Exercise launcher code without changing macOS settings or starting Splash."""
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from model_download_hf import is_main_gguf, collision_suffix

SCRIPT = (ROOT / "start-splash.sh").read_text(encoding="utf-8")
MODEL_SELECTION = SCRIPT.split('python3 - "$LAST_MODEL"', 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]


class SplashLauncherTests(unittest.TestCase):
    def test_default_gpu_memory_interactive_and_auto(self):
        default = re.search(r"^DEFAULT_GPU_MEMORY=.*$", SCRIPT, re.M).group()
        selection = SCRIPT.split("# 1) GPU memory selection.", 1)[1].split("\nGPU_LIMIT_MB=", 1)[0]
        selection = selection[selection.index("\n"):]
        for auto, cli, expected in (("0", "", "23"), ("1", "", "23"), ("0", "22", "22")):
            with self.subTest(auto=auto, cli=cli):
                result = subprocess.run(["bash", "-c", default + "\nAUTO=" + auto +
                                         "\nCLI_GPU_MEMORY=" + cli + "\n" + selection +
                                         '\nprintf "\\nRESULT=%s\\n" "$MEMORY_GB"'],
                                        input="\n", text=True, capture_output=True, check=True)
                self.assertIn("RESULT=" + expected, result.stdout)

    def test_no_unauthenticated_nonlocal_bind(self):
        guard = SCRIPT.split("# Never inherit disabled authentication", 1)[1]
        guard = guard[guard.index("\n"):].split("# 4) Port selection.", 1)[0]
        def launch_guard(host, key):
            return subprocess.run(["bash", "-c", guard + '\nprintf "OK\\n"'],
                                  input="", text=True, capture_output=True,
                                  env={**os.environ, "BIND_HOST": host, "API_KEY": key})
        self.assertNotEqual(launch_guard("0.0.0.0", "").returncode, 0)
        self.assertEqual(launch_guard("127.0.0.1", "").returncode, 0)
        self.assertEqual(launch_guard("0.0.0.0", "configured").returncode, 0)
        self.assertIn('read -r -s -p "Splash API Key：" API_KEY', guard)

    def test_auto_gguf_without_terminal_or_projector(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "Q4"
            model.mkdir()
            (model / "demo-Q4.gguf").write_bytes(b"test")
            out = Path(tmp) / "model.json"
            subprocess.run([sys.executable, "-", "", "", "1", str(out), "", "", str(model)],
                           input=MODEL_SELECTION, text=True, start_new_session=True, check=True,
                           env={**os.environ, "HOME": tmp, "PYTHONPATH": str(ROOT / "lib")})
            self.assertFalse(json.loads(out.read_text())["image_enabled"])

    def test_auto_key_is_not_printed_to_logs(self):
        block = SCRIPT[SCRIPT.index("MANUAL_KEY=0"):SCRIPT.index("# 4) Port selection.")]
        stubs = """
            AUTO=1 USE_APP_KEY=0 KEYCHAIN_READABLE=1 SAVED_KEY="" DISABLED_SENTINEL=disabled
            get_saved_key() { return 0; }
            save_key() { return "$SAVE_STATUS"; }
            python3() { echo dummy-key; }
        """
        for status in (0, 1):
            result = subprocess.run(["bash", "-c", stubs + block], text=True, capture_output=True,
                                    env={**os.environ, "SAVE_STATUS": str(status)})
            self.assertEqual(result.returncode, status)
            self.assertNotIn("dummy-key", result.stdout + result.stderr)

    def test_local_model_identification_preserves_nomtp_and_collision_suffix(self):
        tree = ast.parse(MODEL_SELECTION)
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in ("local_id", "gguf_identity")]
        namespace = {"os": os, "re": re, "is_main_gguf": is_main_gguf,
                     "collision_suffix": collision_suffix}
        exec(compile(ast.Module(body=functions, type_ignores=[]), "launcher", "exec"), namespace)
        local_id = namespace["local_id"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ids = []
            for suffix in ("a"*12, "b"*12):
                folder = root / ("Q4_K_M--" + suffix)
                folder.mkdir()
                path = folder / "model-Q4_K_M.gguf"
                path.write_bytes(b"test")
                ids.append(local_id(str(folder)))
            self.assertNotEqual(*ids)
            for name in ("model-Q4-NoMTP.gguf", "model-Q4-MTP-v2.gguf"):
                path = root / name
                path.write_bytes(b"test")
                self.assertTrue(local_id(str(path)).startswith("local/"))
        self.assertFalse(is_main_gguf("mmproj-f16.gguf"))
        self.assertFalse(is_main_gguf("dflash-Q4.gguf"))


if __name__ == "__main__":
    unittest.main()
