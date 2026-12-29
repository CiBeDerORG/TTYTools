"""Exercise the real menu, component plan and queue with small, offline Hub listings."""
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))
import image_component_menu as ui
import image_download_queue as downloads
import model_download_hf as hf
import model_download_queue as queue

spec = importlib.util.spec_from_file_location("menu", LIB / "model-download.py")
menu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(menu)


def listing(*names):
    return [{"rfilename": n, "size": 100, "blobId": "e" * 40} for n in names]


PREFIX = "omni_v0.2/qwen-image-2.1-omni-v0.2-"
OMNI = listing("qwen-image-2.1-step90000-Q4_K_M.gguf", PREFIX + "Q4_K_M.gguf", PREFIX + "Q6_K.gguf",
               PREFIX + "INT8-ConvRot-comfy.safetensors", PREFIX + "BF16/config.json",
               PREFIX + "BF16/diffusion_pytorch_model.safetensors",
               *[f"omni_v0.2/chatrlabs-omni-turbo-v0.2-{n}step-fp32.safetensors" for n in (4, 8)],
               *[f"omni_v0.2/ComfyUI_workflows/omni-v0.2-{n}step-{mode}.json"
                 for n in (4, 8, 35) for mode in ("i2i", "t2i")])
COMFY = listing("text_encoders/qwen3vl_8b_int8_convrot.safetensors",
                "text_encoders/qwen3vl_8b_bf16.safetensors", "vae/qwen_image_2.1_vae_bf16.safetensors")
BASE = listing("text_encoder/config.json", "text_encoder/model.safetensors",
               "processor/tokenizer.json", "processor/preprocessor_config.json",
               "vae/config.json", "vae/diffusion_pytorch_model.safetensors")


class ComponentMenuTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.identity = {"uuid": "test", "relative": "models"}
        self.hub = {ui.OMNI: ("a" * 40, OMNI), ui.COMFY: ("b" * 40, COMFY), ui.QWEN: ("c" * 40, BASE)}
        self.info = stack.enter_context(patch.object(hf, "model_info", side_effect=lambda b, r, a: self.hub[r]))
        self.start = stack.enter_context(patch.object(queue, "service_start"))
        self.aria = stack.enter_context(patch.object(menu, "ensure_aria2", return_value=True))
        stack.enter_context(patch.object(queue, "repository_identity", return_value=self.identity))
        stack.enter_context(patch.object(queue, "mounted_repository", return_value=self.root))
        stack.enter_context(patch.object(queue, "ROOT", self.root / "state"))
        stack.enter_context(patch.object(queue.common, "get_logger"))
        stack.enter_context(patch.object(hf, "token", return_value=""))
        stack.enter_context(patch.object(hf, "projectors", side_effect=AssertionError("GGUF projector menu")))
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))

    def choose(self, *answers):
        with patch("builtins.input", side_effect=[hf.OFFICIAL + "/" + ui.OMNI + "/tree/main", *answers]):
            menu.choose_model(False)
        return queue.tasks()

    def test_link_pins_two_repositories_and_reuses_shared_components(self):
        tasks = self.choose("", "", "2", "y")
        self.assertEqual(len(tasks), 6)
        self.assertTrue(all(t["revision"] == self.hub[t["repo"]][0] and t["kind"] == "image_component"
                            for t in tasks))
        self.assertEqual(self.info.call_count, 2)
        for t in tasks:
            self.assertFalse(hf.is_main_gguf(t["name"]))
            if t["repo"] == ui.OMNI:
                self.assertTrue(t["files"][0]["remote"].startswith("omni_v0.2/"))
            if t["role"] in ("workflows", "loras"):
                self.assertIn("8step", t["name"])
        self.assertEqual(len(self.choose("1", "2", "2", "y")), 7)
        self.assertIn("复用任务", self.output.getvalue())
        self.assertEqual(len(list((self.root / "Image/manifests").glob("*.json"))), 2)

    def test_default_and_main_only_do_not_include_turbo(self):
        with patch("builtins.input", side_effect=["3", "6", "", "", "", "y", "0"]):
            menu.image_menu()
        tasks = queue.tasks()
        self.assertEqual(len(tasks), 5)
        self.assertEqual(sum(t["role"] == "loras" for t in tasks), 0)
        self.assertTrue(all("35step" in t["name"] for t in tasks if t["role"] == "workflows"))
        self.info.reset_mock()
        self.assertEqual(len(self.choose("2", "", "3", "y")), 6)
        self.info.assert_called_once_with(hf.OFFICIAL, ui.OMNI, "")

    def test_cancel_does_not_create_tasks_or_external_files(self):
        for cancel in ("0", "０"):
            with self.subTest(cancel=cancel):
                self.output.seek(0)
                self.output.truncate()
                self.assertFalse(self.choose("1", "1", "3", cancel))
                self.assertIn("已取消本次选择，未创建下载任务", self.output.getvalue())
        self.assertIn("4step-i2i.json", self.output.getvalue())
        self.assertFalse((self.root / "Image").exists())
        self.start.assert_not_called()
        self.aria.assert_not_called()

    def test_custom_combo_and_replacement(self):
        with patch("builtins.input", side_effect=["4", ui.COMFY, "1,3", "1", "2", "a", ui.OMNI,
                                                "1", "d", "2", "y", "0"]):
            menu.image_menu()
        records = sorted((self.root / "Image/manifests").glob("*.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text())
        self.assertEqual({c["repo"] for c in record["components"]}, {ui.COMFY, ui.OMNI})
        self.assertEqual({t["role"] for t in queue.tasks()}, {"diffusion_models", "text_encoders"})
        self.assertTrue(any("int8" in t["name"] for t in queue.tasks()))

    def test_diffusers_only_uses_paired_groups_from_the_original_base(self):
        tasks = self.choose("1", "4", "2", "y")
        self.assertEqual({t["role"] for t in tasks}, {"diffusion_models", "processor", "vae", "text_encoders"})
        self.assertEqual({t["repo"] for t in tasks}, {ui.OMNI, ui.QWEN})
        self.assertTrue(all(len(t["files"]) == 2 for t in tasks))

    def test_space_and_contention_preflight(self):
        tasks = self.choose("1", "1", "4", "y")
        for t in tasks:
            queue.update(t["id"], done=25)
        record = json.loads(next((self.root / "Image/manifests").glob("*.json")).read_text())
        plan = downloads.preview(self.root, self.identity, record["components"])
        self.assertEqual((plan["total"], plan["missing"], plan["reserved"]), (300, 225, 225))
        with patch.object(downloads.shutil, "disk_usage") as usage:
            usage.return_value.free = 2
            with self.assertRaisesRegex(ValueError, "空间不足"):
                downloads.enqueue_bundle(self.root, self.identity, "low", record["components"], hf.OFFICIAL)
        self.assertEqual(len(list((self.root / "Image/manifests").glob("*.json"))), 1)


if __name__ == "__main__":
    unittest.main()
