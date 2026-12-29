"""Offline snapshots of Hub image-component layouts. No model weights are read."""
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import image_components as catalog
import model_download_hf as hf


OMNI = "chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized"
COMFY = "Comfy-Org/Qwen-Image-2.1"


def entry(path):
    if path.endswith((".gguf", ".safetensors")):
        return {"rfilename": path, "size": 100, "lfs": {"sha256": "A" * 64}}
    return {"rfilename": path, "size": 10, "blobId": "b" * 40}


def omni_tree():
    # Hub revision d0d74a2. The original v0.1 is at the repository root.
    paths = [".gitattributes", "BENCHMARK.md", "BENCHMARK_METHOD.md", "LEADERBOARD.md", "LICENSE", "Notice"]
    for folder, build, turbo, workflow, steps in (
        ("", "step90000", "", "Qwen-Image-2.1-Uncensored-Omni-", ("35step", "Turbo-8step")),
        ("omni_v0.2/", "omni-v0.2", "v0.2-", "omni-v0.2-", ("35step", "4step", "8step")),
    ):
        prefix = folder + "qwen-image-2.1-" + build + "-"
        paths.extend(prefix + quant + ".gguf" for quant in ("BF16", "Q4_0", "Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0"))
        paths.extend(prefix + quant + "-comfy.safetensors" for quant in ("FP8", "INT8-ConvRot", "NVFP4"))
        for quant in ("BF16", "FP8-torchao", "INT8-bnb", "NF4-bnb"):
            paths.extend(prefix + quant + "/" + filename for filename in ("config.json", "diffusion_pytorch_model.safetensors"))
        paths.extend(folder + f"chatrlabs-omni-turbo-{turbo}{step}step-fp32.safetensors"
                     for step in ((4, 8) if folder else (4,)))
        paths.extend(folder + "ComfyUI_workflows/" + workflow + f"{step}-{mode}" +
                     (".json" if folder else "-example.json") for step in steps for mode in ("t2i", "i2i"))
        paths.extend(folder + name for name in ("ComfyUI_workflows/woman.png", "README.md", "SHA256SUMS"))
    return [entry(path) for path in paths]


def comfy_tree():
    # Hub revision aacf31a.
    paths = [".gitattributes", "README.md", "vae/qwen_image_2.1_vae_bf16.safetensors",
             "loras/qwen_image_2.1_turbo_lora_avg_rank_178_bf16.safetensors"]
    paths += [f"diffusion_models/qwen_image_2.1_{mode}{q}.safetensors"
              for mode in ("", "turbo_") for q in ("bf16", "int8_convrot")]
    paths += [f"loras/p_q_image_2.1_{v}_comfyui_bf16.safetensors" for v in (
              "5_steps_v0.1", "6_steps_upsampled_v0.2", "6_steps_v0.2", "8_steps_v0.1")]
    paths += [f"model_patches/qwen_image_2.1_fun_controlnet_union_{q}.safetensors" for q in ("bf16", "int8_convrot")]
    paths += [f"text_encoders/qwen3.5_9b_qwen_image_2.1_pe_{mode}{q}.safetensors"
              for mode in ("t2i", "i2i") for q in (".int8_convrot", "_w4a8")]
    paths += [f"text_encoders/qwen3vl_8b_{q}.safetensors" for q in ("bf16", "int8_convrot", "w4a8")]
    return [entry(path) for path in paths]


class ImageComponentsTests(unittest.TestCase):
    def test_omni_all_versions_formats_and_workflows(self):
        tree = omni_tree()
        self.assertEqual(len(tree), 59)
        self.assertTrue(catalog.is_component_repo(OMNI, tree))
        self.assertTrue(hf.scan_groups(OMNI, tree)[1]["components"])
        rows = catalog.discover(OMNI, tree)
        self.assertEqual(rows, catalog.discover(OMNI, tree[::-1]))
        self.assertEqual(len(rows), 39)
        for version, loras, workflows in (("v0.1", 1, 4), ("v0.2", 2, 6)):
            items = [row for row in rows if row["version"] == version]
            self.assertEqual(Counter(row["role"] for row in items),
                             {"diffusion_models": 13, "loras": loras, "workflows": workflows})
            self.assertEqual(Counter(row["format"] for row in items if row["role"] == "diffusion_models"),
                             {"GGUF": 6, "ComfyUI": 3, "Diffusers": 4})
            for row in items:
                files = row["files"]
                self.assertNotIn("/", row["name"])
                for item in files:
                    self.assertEqual(item["remote"].startswith("omni_v0.2/"), version == "v0.2")
                    self.assertEqual(item["name"], item["remote"].rsplit("/", 1)[-1])
                if row["format"] == "Diffusers":
                    self.assertEqual([f["name"] for f in files], ["config.json", "diffusion_pytorch_model.safetensors"])
                    self.assertEqual(files[0]["remote"].split("/")[-2], row["name"])
                    self.assertEqual(files[0]["git_blob"], "b" * 40)
                    self.assertEqual(files[1]["sha256"], "a" * 64)
                else:
                    self.assertEqual([f["name"] for f in files], [row["name"]])

    def test_comfy_org_all_roles_and_prefixed_split_files(self):
        tree = comfy_tree()
        self.assertEqual(len(tree), 21)
        self.assertTrue(catalog.is_component_repo(COMFY, tree))
        for prefix in ("", "split_files/"):
            rows = catalog.discover(COMFY, [entry(prefix + e["rfilename"]) for e in tree])
            self.assertEqual(Counter(row["role"] for row in rows),
                             {"diffusion_models": 4, "text_encoders": 7, "loras": 5, "model_patches": 2, "vae": 1})
            self.assertTrue(all(row["files"][0]["remote"] == prefix + row["role"] + "/" + row["name"] for row in rows))
            self.assertEqual(Counter(row["version"] for row in rows), {"": 15, "v0.1": 2, "v0.2": 2})

    def test_independent_components_require_image_signals(self):
        for name, role in (("qwen-image-2.1-Q6_K.gguf", "diffusion_models"),
                           ("flux2-klein-4b-Q8_0.gguf", "diffusion_models"),
                           ("qwen_image_2.1_vae.safetensors", "vae"),
                           ("qwen-image-lora.safetensors", "loras"),
                           ("controlnet/canny.safetensors", "controlnet"),
                           ("split_files/text_encoders/clip_l.safetensors", "text_encoders"),
                           ("ComfyUI_workflows/sample.json", "workflows")):
            with self.subTest(name=name):
                tree = [entry(name)]
                self.assertTrue(catalog.is_component_repo("owner/custom", tree))
                row, = catalog.discover("owner/custom", tree)
                self.assertEqual(row["role"], role)
                self.assertEqual(row["version"], "")
                self.assertEqual(row["files"][0]["remote"], name)
        for repo, names in (("owner/Qwen3-VL", ["qwen3vl-Q8_0.gguf", "mmproj-f16.gguf", "draft/x-Q4.gguf"]),
                            ("owner/model-mlx-4bit", ["config.json", "model.safetensors", "tokenizer.json"]),
                            ("owner/LoRA", ["adapter_config.json", "adapter_model.safetensors"]),
                            ("owner/mflux", ["transformer/0.safetensors", "text_encoder/0.safetensors",
                                              "vae/0.safetensors", "processor/tokenizer.json"])):
            tree = [entry(path) for path in names]
            self.assertFalse(catalog.is_component_repo(repo, tree))
            self.assertEqual(catalog.discover(repo, tree), [])

    def test_native_diffusers_remains_a_pipeline_with_extractable_groups(self):
        repo = "Qwen/Qwen-Image-2.1"
        paths = ["model_index.json", "processor/tokenizer.json", "processor/preprocessor_config.json",
                 "text_encoder/generation_config.json",
                 "vae/config.json", "vae/diffusion_pytorch_model.safetensors", "scheduler/scheduler_config.json"]
        for folder, stem, count in (("transformer", "diffusion_pytorch_model", 2), ("text_encoder", "model", 4)):
            paths.extend([folder + "/config.json", folder + "/" + stem + ".safetensors.index.json"])
            paths.extend(f"{folder}/{stem}-{i:05d}-of-{count:05d}.safetensors" for i in range(1, count + 1))
        tree = [entry(path) for path in paths]
        self.assertFalse(catalog.is_component_repo(repo, tree))
        self.assertTrue(hf.scan_groups(repo, tree)[1]["image"])
        rows = catalog.discover(repo, tree)
        self.assertEqual({r["role"]: len(r["files"]) for r in rows},
                         {"diffusion_models": 4, "processor": 2, "text_encoders": 7, "vae": 2})
        for remove in ("transformer/config.json", "text_encoder/model.safetensors.index.json", paths[-1]):
            with self.subTest(remove=remove), self.assertRaises(ValueError):
                catalog.discover(repo, [f for f in tree if f["rfilename"] != remove])

    def test_validate_serialized_paths_types_hashes_and_names(self):
        group = next(r for r in catalog.discover(OMNI, omni_tree()) if r["format"] == "Diffusers")
        config, weights = group["files"]
        for changes in ({"name": "../config.json"}, {"name": "another.json"}, {"remote": "else/config.json"},
                        {"remote": "dir/../config.json"}, {"remote": "x\\config.json"}, {"remote": "x/%2e/config.json"},
                        {"name": "nested/config.json"}, {"size": 0}, {"size": True}, {"git_blob": ""},
                        {"sha256": "f" * 64}, {"git_blob": 123}, {"sha256": "g" * 64}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                catalog.validate_component(group["role"], [dict(config, **changes), weights])
        for role, name in (("unknown", "x.safetensors"), ("workflows", "model_index.json"),
                           ("workflows", "run.py"), ("processor", "model.safetensors"), ("loras", "x.gguf"),
                           ("diffusion_models", "mmproj.gguf"), ("diffusion_models", "qwen3-Q8_0.gguf"),
                           ("vae", "x.bin"), ("vae", "x.pt"), ("vae", "text_encoders/x.safetensors")):
            with self.subTest(role=role, name=name), self.assertRaises(ValueError):
                catalog.validate_component(role, [hf.manifest_file(entry(name), name.split("/")[-1])])
        with self.assertRaisesRegex(ValueError, "冲突"):
            catalog.validate_component(group["role"], [config, weights, dict(config, name="CONFIG.json",
                                       remote=config["remote"].replace("config.json", "CONFIG.json"))])

    def test_unsafe_or_redacted_choices_cannot_poison_unrelated_ones(self):
        safe = entry("vae/qwen_image_vae.safetensors")
        ignored = [{"rfilename": p} for p in ("README.md", ".gitattributes", "example.png", "workflows/x.py", "vae/x.bin")]
        for bad in (entry("vae/../vae/x.safetensors"), entry("vae/%2f/x.safetensors"),
                    dict(safe, lfs={"sha256": "*" * 64}), dict(safe, lfs={}), dict(safe, size=False)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    catalog.discover(COMFY, [bad])
                errors = []
                rows = catalog.discover(COMFY, [*ignored, bad, entry("vae/working.safetensors")], issues=errors)
                self.assertEqual(len(errors), 1)
                self.assertIn(bad["rfilename"], errors[0])
                self.assertEqual([row["name"] for row in rows], ["working.safetensors"])


if __name__ == "__main__":
    unittest.main()
