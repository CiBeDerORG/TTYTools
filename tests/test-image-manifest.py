import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import model_download_hf as hf


def entry(path, size=5):
    return {"rfilename": path, "size": size, "blobId": "a" * 40}


def pipeline(tokenizer="tokenizer"):
    """Small fixtures matching mflux-community's actual component-relative weight maps."""
    files = {tokenizer + "/tokenizer.json": "{}", tokenizer + "/tokenizer_config.json": "{}",
             tokenizer + "/chat_template.jinja": "{{ messages }}"}
    for role, count in (("transformer", 2), ("text_encoder", 2), ("vae", 1)):
        shards = {f"layer{i}": f"{i}.safetensors" for i in range(count)}
        files.update({f"{role}/{name}": "weights" for name in shards.values()})
        files[role + "/model.safetensors.index.json"] = json.dumps(
            {"metadata": {"quantization_level": "8", "mflux_version": "0.24.0"}, "weight_map": shards})
    if tokenizer != "tokenizer":
        files["manifest.json"] = json.dumps({"sha256": "c" * 64})
    if tokenizer == "processor":
        files.update({name + "/config.json": "{}" for name in ("text_encoder", "transformer", "vae")})
        files["processor/preprocessor_config.json"] = "{}"
        files["scheduler/scheduler_config.json"] = "{}"
        files["model_index.json"] = json.dumps({"_class_name": "QwenImage21Pipeline",
            "scheduler": ["diffusers", "FlowMatchEulerDiscreteScheduler"],
            "processor": ["transformers", "Qwen3VLProcessor"], "sample_sigmas": [1, 0.97]})
    return files


def write_files(root, files):
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")


class ImageManifestTests(unittest.TestCase):
    def test_mflux_layouts_keep_paths_and_one_variant(self):
        for model, tokenizer, variant in (
            ("flux2-klein-4b-mflux-q8", "tokenizer", "IMAGE-Q8"),
            ("flux2-klein-9b-mflux-q6", "tokenizer", "IMAGE-Q6"),
            ("flux-3-image-klein-mflux-bf16", "text_encoder", "IMAGE-BF16"),
            ("qwen-image-2-1-mflux-q4", "processor", "IMAGE-Q4"),
            ("qwen-image-2-1-turbo-mflux-q8", "processor", "IMAGE-Q8"),
            ("flux2-klein-4b-8bit", "tokenizer", "IMAGE-Q8"),
        ):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as temp:
                files = pipeline(tokenizer)
                items = [entry(n) for n in reversed(files)]
                items[0]["lfs"] = {"sha256": "B" * 64}
                variants, stats, issues = hf.scan_groups("mflux-community/" + model, items)
                self.assertEqual(issues, [])
                self.assertTrue(stats["image"])
                self.assertTrue(hf.is_image_variant(variant))
                self.assertEqual(list(variants), [variant])
                selected = variants[variant]
                self.assertEqual([f["name"] for f in selected], sorted(files))
                self.assertTrue(all(f["remote"] == f["name"] for f in selected))
                self.assertIn("b" * 64, {f["sha256"] for f in selected})
                self.assertIn("a" * 40, {f["git_blob"] for f in selected})
                folder = Path(temp) / ".ttytools-downloads" / "1234abcd"
                write_files(folder, files)
                self.assertTrue(hf.is_image_folder(folder))
                self.assertEqual(hf.check_image_folder(folder), [])

    def test_diffusers_unet_dual_encoders_and_nested_files(self):
        files = {"model_index.json": json.dumps({"_class_name": "StableDiffusionXLPipeline",
                 "text_encoder_2": ["transformers", "CLIPTextModel"], "safety_checker": [None, None]}),
                 "unet/diffusion_pytorch_model.safetensors": "weights", "vae/model.safetensors": "weights",
                 "text_encoder/model.safetensors": "weights", "text_encoder_2/model.safetensors": "weights",
                 "tokenizer/vocab.json": "{}", "tokenizer/merges.txt": "merge",
                 "tokenizer_2/spiece.model": "tokenizer", "processor/subdir/tokenizer_config.json": "{}",
                 "scheduler/scheduler_config.json": "{}"}
        skip = ["model.safetensors", "ae.safetensors", "variants/fp8/model.safetensors", ".gitattributes",
                "README.md", "assets/a.jpg", "config.py", "unet/model.bin", "unet/test.py",
                "transformer/example.png", "text_encoder/README.md", "vae/examples.pt", "examples/test.json"]
        variants, stats, issues = hf.scan_groups("owner/sdxl", [entry(n) for n in [*files, *skip]])
        self.assertTrue(stats["image"])
        self.assertEqual(issues, [])
        self.assertEqual({f["name"] for f in variants["IMAGE"]}, set(files))
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_files(folder, files)
            self.assertFalse(hf.check_image_folder(folder))
            (folder / "text_encoder_2/model.safetensors").unlink()
            self.assertIn("text_encoder_2", str(hf.check_image_folder(folder)))

    def test_incomplete_image_cannot_fall_back_to_flat_mlx(self):
        for missing in ("transformer/", "vae/", "text_encoder/", "tokenizer/", "transformer/0.safetensors",
                        "transformer/model.safetensors.index.json"):
            with self.subTest(missing=missing):
                items = [entry(n) for n in pipeline() if not n.startswith(missing)]
                items.extend([entry("config.json"), entry("model.safetensors")])
                variants, stats, issues = hf.scan_groups("owner/flux-4bit", items)
                self.assertEqual(variants, {})
                self.assertTrue(stats["image"])
                self.assertEqual(stats["invalid"], 1)
                self.assertTrue(issues)

    def test_safe_names_and_flat_tasks(self):
        self.assertEqual(hf.relative_name("encoder/sub/weights.bin"), "encoder/sub/weights.bin")
        for bad in (None, 2, "", ".", "..", ".hidden", "/tmp/path", "foo//bar", "foo/", "foo/../bar",
                    "foo/./bar", "foo/.bar", "x\\y", "C:/path", "x\r\ny", "x/\tfile", "x/\0",
                    "foo/bar. ", "foo/%2e%2e/bar", "foo/\x1b[2J", "file.safetensors.aria2/config.json"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hf.relative_name(bad)
        with self.assertRaises(ValueError):
            hf.manifest_file(entry("text_encoder/config.json"), "text_encoder/config.json")
        for bad in ("MLX-4bit", "IMAGE-Q9", "IMAGE-Q8/x", "IMAGE-"):
            self.assertFalse(hf.is_image_variant(bad))

    def test_reject_manifest_collisions_and_untrusted_paths(self):
        files = hf.groups("owner/flux", [entry(n) for n in pipeline()])["IMAGE"]
        for name in ("transformer/0.safetensors", "transformer/0.safetensors/extra.safetensors",
                     "transformer/../other.safetensors", "text_encoder/custom.py", "config.yaml",
                     "vae/x.bin", "tokenizer/TOKENIZER.json", "tokenizer//config.json"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                hf.validate_image_manifest(files + [dict(files[0], name=name, remote=name)])
        for bad in ({"remote": "foo"}, {"name": "foo"}, {"size": 0}, {"size": True},
                    {"sha256": "g" * 64}, {"git_blob": 12}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hf.validate_image_manifest([dict(files[0], **bad), *files[1:]])
        for other in ("transformer/EXAMPLE.safetensors", "transformer/example.safetensors/config.json"):
            with self.subTest(other=other):
                scan = [entry(n) for n in [*pipeline(), "transformer/example.safetensors", other]]
                self.assertFalse(hf.groups("owner/flux", scan))

    def test_hidden_lfs_digest_does_not_produce_unverified_image_task(self):
        items = [entry(n) for n in pipeline()]
        items[-1]["lfs"] = {"sha256": "*" * 64}
        groups, stats, issues = hf.scan_groups("owner/gated-image", items)
        self.assertFalse(groups)
        self.assertEqual(stats["invalid"], 1)
        self.assertIn("Token", issues[0][1])

    def test_check_directory_missing_empty_malformed_and_unsafe_indices(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            files = pipeline("processor")
            index = "transformer/model.safetensors.index.json"
            for broken in ("not json", "[]", '{"weight_map":{}}', '{"weight_map":{"x":3}}',
                           '{"weight_map":{"x":"../../other.safetensors"}}',
                           '{"weight_map":{"x":"missing.safetensors"}}'):
                with self.subTest(broken=broken):
                    write_files(folder, {**files, index: broken})
                    self.assertIn(index, str(hf.check_image_folder(folder)))
            write_files(folder, files)
            (folder / "scheduler/scheduler_config.json").unlink()
            (folder / "transformer/1.safetensors").unlink()
            (folder / "vae/0.safetensors").write_bytes(b"")
            problems = str(hf.check_image_folder(folder))
            for detail in ("scheduler", "1.safetensors", "空文件"):
                self.assertIn(detail, problems)

    def test_diffusers_named_shards_and_component_index(self):
        names = ["vae/model.safetensors", "text_encoder/model.safetensors", "tokenizer/tokenizer.json",
                 "transformer/diffusion_pytorch_model-00001-of-00002.safetensors",
                 "transformer/diffusion_pytorch_model-00002-of-00002.safetensors"]
        self.assertFalse(hf.groups("owner/unet", [entry(n) for n in names[:-1]]))
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            write_files(folder, {n: "ok" for n in names})
            index = "transformer/diffusion_pytorch_model.safetensors.index.json"
            write_files(folder, {index: json.dumps({"weight_map": {"w": "absent.safetensors"}})})
            self.assertIn("absent.safetensors", str(hf.check_image_folder(folder)))

    def test_symlinked_directories_and_files_fail_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "model"
            write_files(folder, pipeline())
            try:
                (folder / "alias").symlink_to(folder / "vae", target_is_directory=True)
                (folder / "extra.json").symlink_to(folder / "tokenizer/tokenizer.json")
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            issues = str(hf.check_image_folder(folder))
            self.assertIn("alias", issues)
            self.assertIn("extra.json", issues)

    def test_ordinary_gguf_draft_and_flat_mlx_are_unchanged(self):
        files = [entry("config.json"), entry("tokenizer.json"), entry("model.safetensors")]
        variants, stats, issues = hf.scan_groups("owner/4bit", files)
        self.assertEqual(list(variants), ["MLX-4bit"])
        self.assertFalse(stats.get("image"))
        self.assertFalse(issues)
        files += [entry("folder/model-Q4_K_M.gguf"), entry("mmproj.gguf"), entry("draft/model.gguf")]
        variants, stats, issues = hf.scan_groups("owner/model", files)
        self.assertEqual(list(variants), ["Q4_K_M"])
        self.assertEqual(variants["Q4_K_M"][0]["name"], "model-Q4_K_M.gguf")
        self.assertEqual((stats["visual"], stats["auxiliary"]), (1, 1))
        self.assertFalse(issues)


if __name__ == "__main__":
    unittest.main()
