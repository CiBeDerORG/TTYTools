import hashlib
import importlib.util
import io
import json
import os
import plistlib
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import call, patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import model_download_hf as hf
import model_download_queue as queue


def entry(name, data=b"weights"):
    return {"rfilename": name, "size": len(data),
            "lfs": {"sha256": hashlib.sha256(data).hexdigest()}}


class ModelDownloadTest(unittest.TestCase):
    def test_download_menu_groups_models_drafts_and_shared_tasks(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        answers = ["1", "1", "2", "3", "0", "3", "owner/draft", "4", "5", "0",
                   "2", "1", "2", "6", "0", "0"]
        with patch.object(menu.sys, "platform", "darwin"), patch.object(queue, "prepare"), \
                patch.object(queue, "publish_module"), patch("builtins.input", side_effect=answers), \
                patch.object(menu, "choose_model") as choose, patch.object(menu, "task_menu") as tasks, \
                patch.object(menu, "ensure_aria2", return_value=True) as ensure, \
                patch.object(menu.dependencies, "enqueue_draft") as draft, \
                patch.object(menu, "check_downloaded_dependencies") as check, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(menu.main(), 0)
        self.assertIn("5. 下载任务管理", output.getvalue())
        self.assertIn("6. 下载任务管理", output.getvalue())
        self.assertEqual(choose.call_args_list, [call(True), call(False), call(True, image_only=True),
                                                call(False, image_only=True)])
        ensure.assert_called_once_with()
        draft.assert_called_once_with("owner/draft")
        check.assert_called_once_with()
        self.assertEqual(tasks.call_args_list, [call(), call()])

    def test_download_configuration_is_inside_aria2_and_returns_to_service_menu(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        with tempfile.TemporaryDirectory() as tmp, patch.object(queue, "ROOT", Path(tmp)), \
                patch.object(menu.sys, "platform", "darwin"), patch.object(queue, "publish_module"), \
                patch.object(queue, "service_status", return_value="未启动"), \
                patch.object(menu, "show_logs") as logs, patch.object(queue, "service_start") as start, \
                patch("builtins.input", side_effect=["3", "5", "4", "20M", "0", "3", "0", "0"]), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(menu.main(), 0)
            self.assertNotIn("下载任务管理", output.getvalue())
            self.assertIn("3. aria2 服务管理", output.getvalue())
            self.assertEqual(queue.settings()["limit"], "20M")
            logs.assert_called_once_with()
            start.assert_not_called()

    def test_empty_task_menu_refreshes_storage_on_the_configured_volume(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        gib = 1024**3
        usage = [MagicMock(total=100*gib, used=used*gib, free=free*gib)
                 for used, free in [(40, 58), (41, 57)]]
        identity = {"saved_path": "/Volumes/disk/models", "uuid": "saved-uuid", "relative": "models"}
        root = Path("/Volumes/disk 1/models")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(queue.common, "REPOSITORY_CONFIG", Path(tmp) / "repo.path") as config, \
                patch.object(queue, "mounted_repository", return_value=root) as mounted, \
                patch.object(queue, "tasks", return_value=[]), \
                patch.object(shutil, "disk_usage", side_effect=usage) as disk, \
                patch("builtins.input", side_effect=["R", "0"]), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            config.write_text(identity["saved_path"])
            config.with_suffix(".volume.json").write_text(json.dumps(identity))
            menu.task_menu()
        mounted.assert_called_with(identity, mount_if_needed=False)
        self.assertEqual(disk.call_args_list, [call(root), call(root)])
        self.assertIn("暂无下载任务", output.getvalue())
        self.assertIn("总存储量 100.0 GiB · 已使用 40.0 GiB · 可用 58.0 GiB", output.getvalue())
        self.assertIn("总存储量 100.0 GiB · 已使用 41.0 GiB · 可用 57.0 GiB", output.getvalue())

    def test_unavailable_storage_does_not_block_task_management(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        task = {"id": "test", "repo": "a/b", "quant": "Q8", "state": "queued", "done": 0, "total": 10}
        with patch.object(queue, "configured_repository", side_effect=[None, queue.DiskUnavailable()]), \
                patch.object(queue, "tasks", return_value=[task]), patch.object(queue, "request") as request, \
                patch.object(shutil, "disk_usage") as disk, patch("builtins.input", side_effect=["1", "1", "0"]), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            menu.task_menu()
        disk.assert_not_called()
        self.assertEqual(output.getvalue().count("总存储量 — · 已使用 — · 可用 —"), 2)
        self.assertIn("a/b/Q8", output.getvalue())
        request.assert_called_once_with("test", "pause")

    def test_selected_model_draft_only_bypasses_main_and_visual_tasks(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            files = [entry("model-Q4_K_M.gguf"), entry("model-Q8_0.gguf"),
                     entry("mmproj-f16.gguf"), entry("another/mmproj-f16.gguf")]
            with patch.object(queue, "settings", return_value={"endpoint": hf.OFFICIAL}), \
                 patch.object(hf, "token", return_value=""), \
                 patch.object(hf, "model_info", return_value=("a"*40, files)), \
                 patch.object(queue, "repository_identity", return_value={"uuid": "test", "relative": "models"}), \
                 patch.object(queue, "mounted_repository", return_value=root), \
                 patch.object(queue, "tasks", return_value=[]), \
                 patch.object(menu, "discovery_log"), \
                 patch.object(menu, "ensure_aria2", return_value=True), \
                 patch.object(menu.dependencies, "enqueue_draft") as draft, \
                 patch.object(queue, "check_batch_space") as main_space, \
                 patch.object(queue, "enqueue") as main_enqueue, \
                 patch.object(queue, "service_start") as main_start, \
                 patch("builtins.input", side_effect=["author/model", "a", "3", "author/dflash2"]):
                menu.choose_model(False)
                draft.assert_called_once_with("author/dflash2", confirm=True)
                main_space.assert_not_called()
                main_enqueue.assert_not_called()
                main_start.assert_not_called()

    def test_four_download_choices_route_to_correct_components(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            files = [entry("model-Q4_K_M.gguf"), entry("mmproj-f16.gguf")]
            cases = [
                ("1", ["y"], "model", {"model-Q4_K_M.gguf"}, False),
                ("2", ["y"], "visual", {"mmproj-f16.gguf"}, False),
                ("4", ["author/dflash2", "y"], "both",
                 {"model-Q4_K_M.gguf", "mmproj-f16.gguf"}, True),
                ("", ["author/dflash2", "y"], "both",
                 {"model-Q4_K_M.gguf", "mmproj-f16.gguf"}, True),
            ]
            for selection, answers, kind, names, with_draft in cases:
                with self.subTest(selection=selection), \
                     patch.object(queue, "settings", return_value={"endpoint": hf.OFFICIAL}), \
                     patch.object(hf, "token", return_value=""), \
                     patch.object(hf, "model_info", return_value=("a"*40, files)), \
                     patch.object(queue, "repository_identity", return_value={"uuid": "test", "relative": "models"}), \
                     patch.object(queue, "mounted_repository", return_value=root), \
                     patch.object(queue, "tasks", return_value=[]), \
                     patch.object(menu, "discovery_log"), \
                     patch.object(menu, "ensure_aria2", return_value=True), \
                     patch.object(menu.dependencies, "enqueue_draft") as draft, \
                     patch.object(queue, "check_batch_space", return_value=(10, 100)), \
                     patch.object(queue, "enqueue", return_value="task") as enqueue, \
                     patch.object(queue, "service_start"), \
                     patch("builtins.input", side_effect=["author/model", "1", selection, *answers]), \
                     patch("builtins.print") as output:
                    menu.choose_model(False)
                    enqueue.assert_called_once()
                    self.assertEqual(enqueue.call_args.kwargs["kind"], kind)
                    self.assertEqual({f["name"] for f in enqueue.call_args.args[3]}, names)
                    if with_draft:
                        draft.assert_called_once_with("author/dflash2", confirm=True)
                    else:
                        draft.assert_not_called()
                    output.assert_any_call("下载内容：\n  1. 主模型\n  2. 视觉文件\n  3. 草稿\n  4. 全部\n  0. 返回")

    def test_full_download_without_draft_selection_cancels(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            files = [entry("model-Q4_K_M.gguf"), entry("mmproj-f16.gguf")]
            with patch.object(queue, "settings", return_value={"endpoint": hf.OFFICIAL}), \
                 patch.object(hf, "token", return_value=""), \
                 patch.object(hf, "model_info", return_value=("a"*40, files)), \
                 patch.object(queue, "repository_identity", return_value={"uuid": "test", "relative": "models"}), \
                 patch.object(queue, "mounted_repository", return_value=root), \
                 patch.object(queue, "tasks", return_value=[]), \
                 patch.object(menu.common, "configured_path", return_value=None), \
                 patch.object(menu, "discovery_log"), \
                 patch.object(queue, "enqueue") as enqueue, \
                 patch.object(queue, "service_start") as start, \
                 patch.object(menu.dependencies, "enqueue_draft") as draft, \
                 patch("builtins.input", side_effect=["author/model", "1", "4", "", ""]):
                menu.choose_model(False)
                enqueue.assert_not_called()
                start.assert_not_called()
                draft.assert_not_called()

    def test_draft_only_auto_deduplicates_required_repo_across_quantizations(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            variants = {}
            for name in ("Q4_K_M", "Q8_0"):
                filename = f"model-{name}.gguf"
                dest = root / "author/model" / name
                dest.mkdir(parents=True)
                (dest / filename).write_bytes(b"weights")
                variants[name] = [hf.manifest_file(entry(filename), filename)]
            missing = {"ok": False,
                       "error": "cannot resolve author/required-draft: no draft was given"}
            with patch.object(menu.common, "configured_path", return_value=None), \
                 patch.object(menu.dependencies, "preflight", return_value=missing) as preflight, \
                 patch.object(menu, "ensure_aria2", return_value=True), \
                 patch.object(menu.dependencies, "enqueue_draft") as draft, \
                 patch("builtins.input", return_value=""):
                menu.draft_only_download("author/model", list(variants), variants,
                                         {name: name for name in variants}, root)
                self.assertEqual(preflight.call_count, 2)
                draft.assert_called_once_with("author/required-draft", confirm=True)

    def test_draft_only_cancel_does_not_start_queue(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        with patch("builtins.input", return_value="0"), \
             patch.object(menu, "ensure_aria2") as ensure, \
             patch.object(menu.dependencies, "enqueue_draft") as draft:
            menu.draft_only_download("author/model", ["Q4"], {}, {}, Path("/tmp"))
            ensure.assert_not_called()
            draft.assert_not_called()

    def test_group_shards_and_quantizations(self):
        files = [entry(f"UD-Q4_K_XL/model-0000{i}-of-00002.gguf") for i in (1, 2)]
        files += [entry("model-Q8_0.gguf"), entry("mmproj-f16.gguf")]
        groups = hf.groups("author/model", files)
        self.assertEqual(set(groups), {"UD-Q4_K_XL", "Q8_0"})
        self.assertEqual(len(groups["UD-Q4_K_XL"]), 2)
        self.assertEqual(groups["UD-Q4_K_XL"][1]["name"], "model-00002-of-00002.gguf")
        self.assertEqual([f["name"] for f in hf.projectors(files)], ["mmproj-f16.gguf"])

    def test_visual_only_task_joins_existing_main_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            identity = {"uuid": "test", "relative": "models"}
            model = root / "author/model/Q4_K_M"
            model.mkdir(parents=True)
            (model / "model.gguf").write_bytes(b"weights")
            entry_data = hf.manifest_file(entry("mmproj-f16.gguf", b"projector"), "mmproj-f16.gguf")
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "repository_identity", return_value=identity), \
                    patch.object(queue, "mounted_repository", return_value=root), \
                    patch.object(queue.shutil, "which", return_value="/usr/bin/true"):
                tid = queue.enqueue("author/model", "a"*40, "Q4_K_M", [entry_data], hf.OFFICIAL, kind="visual")
                stage = queue.staging(root, queue.get_task(tid))
                stage.mkdir(parents=True)
                (stage / entry_data["name"]).write_bytes(b"projector")
                queue.run_task(queue.get_task(tid))
                self.assertEqual(queue.get_task(tid)["state"], "complete")
                self.assertEqual((model / "mmproj-f16.gguf").read_bytes(), b"projector")
                self.assertEqual((model / "model.gguf").read_bytes(), b"weights")
                self.assertFalse(stage.exists())

    def test_publish_repairs_missing_projector_and_can_replace_local_copy(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("model_publish", Path(__file__).resolve().parents[1] / "lib/model-publish.py")
        pub = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pub)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            external, local = base / "external", base / "local"
            source = external / "author/model/Q4_K_M"
            dest = local / "author/model/Q4_K_M"
            source.mkdir(parents=True)
            dest.mkdir(parents=True)
            (source / "model-Q4_K_M.gguf").write_bytes(b"original weights")
            (source / "mmproj-f16.gguf").write_bytes(b"visual weights")
            (dest / "model-Q4_K_M.gguf").write_bytes(b"original weights")
            with patch.object(pub, "process_uses_path", return_value=False), \
                    patch.object(pub.shutil, "which", return_value=None):
                self.assertEqual(pub.complete_quantization(source, external, local), dest)
                self.assertEqual((dest / "mmproj-f16.gguf").read_bytes(), b"visual weights")
                (dest / "model-Q4_K_M.gguf").write_bytes(b"stale")
                self.assertEqual(pub.copy_quantization(source, external, local, overwrite=True), dest)
                self.assertEqual((dest / "model-Q4_K_M.gguf").read_bytes(), b"original weights")
                self.assertEqual((dest / "mmproj-f16.gguf").read_bytes(), b"visual weights")

    def test_publish_repairs_visual_only_repository_without_overwriting_model(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("model_publish", Path(__file__).resolve().parents[1] / "lib/model-publish.py")
        pub = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pub)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            external, local = base / "external", base / "local"
            source = external / "author/model/Q4_K_M"
            dest = local / "author/model/Q4_K_M"
            source.mkdir(parents=True)
            dest.mkdir(parents=True)
            (source / "mmproj-f16.gguf").write_bytes(b"visual")
            (dest / "model-Q4_K_M.gguf").write_bytes(b"model")
            with patch.object(pub, "process_uses_path", return_value=False):
                self.assertTrue(pub.visual_only_quantization(source))
                pub.complete_quantization(source, external, local)
                self.assertEqual((dest / "model-Q4_K_M.gguf").read_bytes(), b"model")
                self.assertEqual((dest / "mmproj-f16.gguf").read_bytes(), b"visual")

    def test_same_name_projectors_discovered_independently(self):
        entries = [entry("a/mmproj-f16.gguf"), entry("b/mmproj-f16.gguf", b"other"),
                   entry("mmproj-bf16.gguf")]
        files = hf.projectors(entries)
        self.assertEqual(len(files), 3)
        self.assertEqual(len({f["name"].casefold() for f in files}), 3)
        self.assertEqual(files, hf.projectors(list(reversed(entries))))
        self.assertIn("mmproj-bf16.gguf", {f["name"] for f in files})

    def test_import_hashes_never_hold_global_queue_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            identity = {"uuid": "test", "relative": "models"}
            dest = root / "author/model/Q4_K_M"
            dest.mkdir(parents=True)
            (dest / "mmproj-f16.gguf").write_bytes(b"visual")
            files = [hf.manifest_file(entry("model-Q4_K_M.gguf"), "model-Q4_K_M.gguf")]
            verify = hf.verify_file
            count = []
            def checked(path, file, hashes=True):
                if hashes:
                    # The task/menu lock must be available during every hash,
                    # including the final merge into an existing directory.
                    with queue.lock("queue", blocking=False):
                        count.append(path)
                return verify(path, file, hashes)
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "repository_identity", return_value=identity), \
                    patch.object(queue, "mounted_repository", return_value=root), \
                    patch.object(queue.shutil, "which", return_value="/usr/bin/true"):
                task_id = queue.enqueue("author/model", "a"*40, "Q4_K_M", files, hf.OFFICIAL)
                stage = queue.staging(root, queue.get_task(task_id))
                stage.mkdir(parents=True)
                (stage / files[0]["name"]).write_bytes(b"weights")
                with patch.object(hf, "verify_file", side_effect=checked):
                    queue.run_task(queue.get_task(task_id))
                self.assertTrue(count)
                self.assertEqual(queue.get_task(task_id)["state"], "complete")
                self.assertEqual((dest / files[0]["name"]).read_bytes(), b"weights")
                self.assertEqual((dest / "mmproj-f16.gguf").read_bytes(), b"visual")

    def test_capacity_reserves_new_visual_file_on_existing_model_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            identity = {"uuid": "test", "relative": "models"}
            weights = hf.manifest_file(entry("model.gguf", b"weights"), "model.gguf")
            visual = hf.manifest_file(entry("mmproj-f16.gguf", b"vision"), "mmproj-f16.gguf")
            task = {"repository": identity, "repo": "author/model", "quant": "Q4_K_M",
                    "state": "downloading", "total": weights["size"], "done": 3, "files": [weights]}
            with patch.object(queue, "tasks", return_value=[task]):
                reserved, _ = queue.check_batch_space(root, identity, "author/model",
                                                      {"Q4_K_M": [weights, visual]})
                self.assertEqual(reserved, weights["size"] - 3 + visual["size"])
                task.update(state="paused", desired="pause", revision="a"*40)
                # A different task cannot resume a paused task's partial data.
                reserved, _ = queue.check_batch_space(root, identity, "author/model",
                                                      {"Q4_K_M": [weights, visual]}, revision="a"*40)
                self.assertEqual(reserved, weights["size"] - 3 + weights["size"] + visual["size"])
                reserved, _ = queue.check_batch_space(root, identity, "author/model",
                                                      {"Q4_K_M": [weights]}, revision="a"*40)
                self.assertEqual(reserved, weights["size"] - 3)

    def test_progress_never_rounds_incomplete_transfer_to_100(self):
        spec = importlib.util.spec_from_file_location("model_download_menu", Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        self.assertEqual(f"{menu.task_percent({'done': 99999, 'total': 100000}):.1f}", "99.9")
        self.assertEqual(menu.task_percent({"done": 100000, "total": 100000}), 100.0)

    def test_missing_shards_not_offered(self):
        self.assertEqual(hf.groups("author/model", [entry("model-Q4_K_M-00001-of-00002.gguf")]), {})

    def test_duplicate_model_variants_not_silently_combined(self):
        variants = hf.groups("author/model", [entry("a-Q4_K_M.gguf"), entry("b-Q4_K_M.gguf")])
        self.assertEqual(len(variants), 2)
        self.assertEqual({files[0]["remote"] for files in variants.values()},
                         {"a-Q4_K_M.gguf", "b-Q4_K_M.gguf"})

    def test_atomicchat_real_repository_names(self):
        # Snapshot of the actual public repository at 91379ee79ca18743a7345f79ef40b70574eca8cb.
        names = """Qwen4-35B-A3B-AD-25.49GB-NoMTP.gguf
Qwen4-35B-A3B-AD-27.64GB-NoMTP.gguf
Qwen4-35B-A3B-AD-IQ1-NoMTP.gguf
Qwen4-35B-A3B-AD-IQ1-PLE4-Mixed-v1-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ1-PLE4-Mixed-v1-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ1-Quality-v4-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ1-Quality-v4-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ1-Quality-v5-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ1-Quality-v5-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ2-NoMTP.gguf
Qwen4-35B-A3B-AD-IQ2-PLE4-Mixed-v1-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ2-PLE4-Mixed-v1-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ2-Quality-v3-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ2-Quality-v3-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ2_XS-PLE-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ2_XS-PLE-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ2_XXS-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ2_XXS-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ3-NoMTP.gguf
Qwen4-35B-A3B-AD-IQ3-Quality-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ3-Quality-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ3_S-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ3_S-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ4_XS-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ4_XS-00002-of-00002.gguf
Qwen4-35B-A3B-AD-IQ4_XS-v2-00001-of-00002.gguf
Qwen4-35B-A3B-AD-IQ4_XS-v2-00002-of-00002.gguf
Qwen4-35B-A3B-AD-Q4-NoMTP.gguf
Qwen4-35B-A3B-AD-Q4-Quality-00001-of-00002.gguf
Qwen4-35B-A3B-AD-Q4-Quality-00002-of-00002.gguf
Qwen4-35B-A3B-AD-Q4_K_M-00001-of-00002.gguf
Qwen4-35B-A3B-AD-Q4_K_M-00002-of-00002.gguf
Qwen4-35B-A3B-AD-Q4_K_M-Compact-v2-00001-of-00002.gguf
Qwen4-35B-A3B-AD-Q4_K_M-Compact-v2-00002-of-00002.gguf
Qwen4-35B-A3B-AD-Q4_K_M-v2.gguf
Qwen4-35B-A3B-AD-Q5-NoMTP.gguf
Qwen4-35B-A3B-AD-Q5-Quality-00001-of-00002.gguf
Qwen4-35B-A3B-AD-Q5-Quality-00002-of-00002.gguf
Qwen4-35B-A3B-AD-Q5_K_M.gguf
Qwen4-35B-A3B-AD-Q6-NoMTP.gguf
Qwen4-35B-A3B-AD-Q6-Quality-00001-of-00002.gguf
Qwen4-35B-A3B-AD-Q6-Quality-00002-of-00002.gguf
Qwen4-35B-A3B-AD-Q6_K.gguf
Qwen4-35B-A3B-BF16-00001-of-00003.gguf
Qwen4-35B-A3B-BF16-00002-of-00003.gguf
Qwen4-35B-A3B-BF16-00003-of-00003.gguf
Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf
Qwen4-35B-A3B-Q8_0-00002-of-00002.gguf
dflash2/dflash2-Qwen4-35B-A3B-Q4-K-Mixed.gguf
dflash2/dflash2-Qwen4-35B-A3B-Q8_0.gguf
mmproj-Qwen4-35B-A3B-BF16.gguf
mmproj-Qwen4-35B-A3B-F16.gguf""".splitlines()
        variants, stats, issues = hf.scan_groups("AtomicChat/Qwen4-35B-A3B-GGUF", [entry(n) for n in names])
        self.assertEqual((stats["gguf"], stats["primary_files"], stats["visual"], stats["auxiliary"],
                          stats["variants"], stats["primary_selected"]), (52, 48, 2, 2, 29, 48))
        self.assertFalse(issues)
        for name in ("AD-IQ4_XS", "AD-IQ4_XS-v2", "AD-Q4_K_M", "AD-Q4_K_M-Compact-v2",
                     "AD-Q4_K_M-v2", "AD-Q4-NoMTP", "AD-25.49GB-NoMTP"):
            self.assertIn(name, variants)
        self.assertEqual(len(variants["AD-IQ4_XS-v2"]), 2)

    def test_unknown_names_and_nested_collision_and_missing_shard(self):
        files = [entry("a/Q4_K_M/model-00001-of-00002.gguf"),
                 entry("a/Q4_K_M/model-00002-of-00002.gguf"),
                 entry("b/Q4_K_M/model.gguf"), entry("experiment/custom-build.gguf"),
                 entry("broken/model-Q5_K_M-00002-of-00002.gguf"),
                 entry("model-Q8_0-MTP-v2.gguf"), entry("mtp/draft-Q4.gguf")]
        variants, stats, issues = hf.scan_groups("author/model", files)
        self.assertEqual(len(variants), 4)
        self.assertEqual(stats["invalid"], 1)
        self.assertEqual(stats["auxiliary"], 1)
        self.assertIn("custom-build", variants)
        self.assertIn("Q8_0-MTP-v2", variants)
        self.assertEqual(len([n for n in variants if n.startswith("Q4_K_M--")]), 2)
        self.assertEqual(variants, hf.groups("author/model", list(reversed(files))))
        self.assertIn("分片", issues[0][1])

    def test_pinned_tree_pagination_recursion_and_manifest_conversion(self):
        def page(items, link=""):
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = json.dumps(items)
            response.headers = {"Link": link}
            return response
        rev = "a" * 40
        base = hf.OFFICIAL + "/api/models/author/model/tree/" + rev
        first = {"type": "file", "path": "foo/Q4_K_M/model.gguf", "size": 10, "oid": "b"*40,
                 "lfs": {"oid": "c"*64, "size": 10}}
        second = {"type": "file", "path": "nested/data.txt", "size": 3, "oid": "d"*40}
        replies = [page([first], f'<{base}?cursor=2>; rel="next"'), page([second])]
        with patch.object(hf, "urlopen", side_effect=replies) as request, \
                patch.object(hf, "api", return_value={"sha": rev, "siblings": []}):
            version, siblings = hf.model_info(hf.OFFICIAL, "author/model")
        self.assertEqual(version, rev)
        self.assertEqual(len(siblings), 2)
        self.assertIn("recursive=true", request.call_args_list[0].args[0].full_url)
        self.assertEqual(hf.manifest_file(siblings[0], "model.gguf")["sha256"], "c"*64)
        with patch.object(hf, "urlopen", return_value=page([], '<https://evil.invalid/next>; rel="next"')):
            with self.assertRaises(ValueError):
                hf.repository_tree(hf.OFFICIAL, "author/model", rev, "private-token")

    def test_legacy_target_reused_only_on_matching_files(self):
        spec = importlib.util.spec_from_file_location("model_download_menu", Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        repo = "AtomicChat/Qwen4-35B-A3B-GGUF"
        variants = hf.groups(repo, [entry("Qwen4-35B-A3B-AD-Q4-Quality.gguf"), entry("Qwen4-35B-A3B-AD-Q4-NoMTP.gguf")])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity = {"uuid": "test", "relative": "models"}
            task = {"repository": identity, "repo": repo, "quant": "Q4", "files": variants["AD-Q4-Quality"]}
            targets = menu.existing_target_names(variants, root, repo, identity, [task])
            self.assertEqual(targets["AD-Q4-Quality"], "Q4")
            self.assertEqual(targets["AD-Q4-NoMTP"], "AD-Q4-NoMTP")
            self.assertEqual(menu.existing_target_names(variants, root, repo, identity, [])["AD-Q4-Quality"], "AD-Q4-Quality")
            d = root / repo / "Q4"
            d.mkdir(parents=True)
            (d / variants["AD-Q4-Quality"][0]["name"]).write_bytes(b"weights")
            self.assertEqual(menu.existing_target_names(variants, root, repo, identity, [])["AD-Q4-Quality"], "Q4")
            # A new canonical Q4 must not collide with the legacy AD-Q4-Quality folder/task.
            combined = dict(variants, Q4=[hf.manifest_file(entry("model-Q4.gguf"), "model-Q4.gguf")])
            targets = menu.existing_target_names(combined, root, repo, identity, [task])
            self.assertEqual(targets["AD-Q4-Quality"], "Q4")
            self.assertNotEqual(targets["Q4"], "Q4")
            self.assertEqual(len(set(targets.values())), len(targets))

    def test_nomtp_models_validate_in_publishing_repository(self):
        spec = importlib.util.spec_from_file_location("model_publish", Path(__file__).resolve().parents[1] / "lib/model-publish.py")
        pub = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pub)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Qwen4-35B-A3B-AD-Q4-NoMTP.gguf").write_bytes(b"weights")
            self.assertEqual(pub.check_model_folder(root), [])

    def test_mlx_manifest(self):
        group = hf.groups("author/model-4bit", [entry("config.json"), entry("model.safetensors"),
                          entry("tokenizer.json")])
        self.assertEqual(len(group["MLX-4bit"]), 3)

    def test_path_validation(self):
        for value in ("../model", "https://other.example/a/b", "/a/b"):
            with self.assertRaises(ValueError):
                hf.repo_id(value)
        with self.assertRaises(ValueError):
            hf.component("../escape")
        self.assertEqual(hf.repo_id("https://huggingface.co/unsloth/model/tree/main"), "unsloth/model")

    def test_size_and_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.gguf"
            path.write_bytes(b"weights")
            record = hf.manifest_file(entry(path.name), path.name)
            self.assertTrue(hf.verify_file(path, record))
            path.write_bytes(b"WRONG!!")
            self.assertFalse(hf.verify_file(path, record))
            self.assertTrue(hf.verify_file(path, record, hashes=False))

    def test_queue_persists_requests_and_never_duplicates_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repository"
            root.mkdir()
            state = Path(tmp) / "state"
            identity = {"uuid": "test", "relative": "models"}
            files = [hf.manifest_file(entry("model-Q4_K_M.gguf"), "model-Q4_K_M.gguf")]
            with patch.object(queue, "ROOT", state), patch.object(queue, "repository_identity", return_value=identity), patch.object(queue, "mounted_repository", return_value=root):
                task_id = queue.enqueue("author/model", "a" * 40, "Q4_K_M", files, hf.OFFICIAL)
                self.assertEqual(task_id, queue.enqueue("author/model", "a" * 40, "Q4_K_M", files, hf.OFFICIAL))
                queue.request(task_id, "pause")
                self.assertEqual(queue.get_task(task_id)["desired"], "pause")
                queue.request(task_id, "run")
                self.assertEqual(queue.get_task(task_id)["state"], "queued")
                self.assertEqual(queue.target(root, queue.get_task(task_id)), root / "author/model/Q4_K_M")
                self.assertEqual(len(queue.tasks()), 1)

    def test_existing_directory_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repository"
            dest = root / "author/model/Q4_K_M"
            dest.mkdir(parents=True)
            path = dest / "model-Q4_K_M.gguf"
            path.write_bytes(b"wrong")
            files = [hf.manifest_file(entry(path.name), path.name)]
            with patch.object(queue, "ROOT", Path(tmp) / "state"), patch.object(queue, "repository_identity", return_value={"uuid":"test","relative":"models"}), patch.object(queue, "mounted_repository", return_value=root):
                with self.assertRaises(ValueError):
                    queue.enqueue("author/model", "a" * 40, "Q4_K_M", files, hf.OFFICIAL)
                self.assertEqual(path.read_bytes(), b"wrong")

    def test_pause_acknowledged_only_after_worker_settles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            identity = {"uuid":"test","relative":"models"}
            files = [hf.manifest_file(entry("model-Q4_K_M.gguf"), "model-Q4_K_M.gguf")]
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "repository_identity", return_value=identity), \
                    patch.object(queue, "mounted_repository", return_value=root):
                tid = queue.enqueue("author/model", "a"*40, "Q4_K_M", files, hf.OFFICIAL)
                self.assertIsNotNone(queue.claim(tid))
                queue.request(tid, "pause")
                self.assertEqual(queue.get_task(tid)["state"], "pausing")
                queue.update(tid, state="downloading", done=2)
                self.assertEqual(queue.get_task(tid)["state"], "pausing")
                with self.assertRaises(ValueError):
                    queue.cleanup_task(tid)
                queue.settle(tid)
                self.assertEqual(queue.get_task(tid)["state"], "paused")
                stage = queue.staging(root, queue.get_task(tid))
                stage.mkdir(parents=True)
                (stage / "partial").write_bytes(b"partial")
                queue.cleanup_task(tid)
                self.assertFalse(stage.exists())
                self.assertEqual(queue.tasks(), [])

    def test_reselect_cancelled_task_resumes_same_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            identity = {"uuid":"test","relative":"models"}
            files = [hf.manifest_file(entry("model-Q4_K_M.gguf"), "model-Q4_K_M.gguf")]
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "repository_identity", return_value=identity), \
                    patch.object(queue, "mounted_repository", return_value=root):
                tid = queue.enqueue("author/model", "a"*40, "Q4_K_M", files, hf.OFFICIAL)
                queue.request(tid, "cancel")
                self.assertEqual(queue.enqueue("author/model", "a"*40, "Q4_K_M", files, hf.OFFICIAL), tid)
                self.assertEqual(queue.get_task(tid)["state"], "queued")

    def test_delete_queued_task_removes_only_its_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repository"
            root.mkdir()
            identity = {"uuid": "test", "relative": "models"}
            files = [hf.manifest_file(entry("model-Q4_K_M.gguf"), "model-Q4_K_M.gguf")]
            with patch.object(queue, "ROOT", Path(tmp) / "state"), \
                    patch.object(queue, "repository_identity", return_value=identity), \
                    patch.object(queue, "mounted_repository", return_value=root):
                tid = queue.enqueue("author/model", "a" * 40, "Q4_K_M", files, hf.OFFICIAL)
                other = queue.enqueue("author/another", "a" * 40, "Q4_K_M", files, hf.OFFICIAL)
                stage = root / ".ttytools-downloads" / tid
                stage.mkdir(parents=True)
                (stage / "partial.gguf").write_bytes(b"partial")
                (stage / "partial.gguf.aria2").write_bytes(b"control")
                other_stage = root / ".ttytools-downloads" / other
                other_stage.mkdir(parents=True)
                (other_stage / "keep").write_bytes(b"keep")
                queue.delete_task(tid)
                self.assertFalse(stage.exists())
                self.assertFalse(queue.task_path(tid).exists())
                self.assertEqual((other_stage / "keep").read_bytes(), b"keep")
                self.assertEqual(queue.get_task(other)["state"], "queued")
                self.assertIsNone(queue.claim(tid))
                self.assertEqual(queue.claim(other)["id"], other)

    def test_delete_active_task_waits_for_worker_and_preserves_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repository"
            root.mkdir()
            identity = {"uuid": "test", "relative": "models"}
            files = [hf.manifest_file(entry("model-Q4_K_M.gguf"), "model-Q4_K_M.gguf")]
            with patch.object(queue, "ROOT", Path(tmp) / "state"), \
                    patch.object(queue, "repository_identity", return_value=identity), \
                    patch.object(queue, "mounted_repository", return_value=root):
                tid = queue.enqueue("author/model", "a" * 40, "Q4_K_M", files, hf.OFFICIAL)
                queue.claim(tid)
                stage = queue.staging(root, queue.get_task(tid))
                stage.mkdir(parents=True)
                (stage / "partial").write_bytes(b"partial")
                published = queue.target(root, queue.get_task(tid))
                published.mkdir(parents=True)
                (published / "keep").write_bytes(b"model")
                seen = threading.Event()
                def finish_writer():
                    with queue.lock("worker"):
                        deadline = time.monotonic() + 5
                        while queue.get_task(tid)["desired"] != "cancel" and time.monotonic() < deadline:
                            time.sleep(0.01)
                        seen.set()
                        time.sleep(0.1)
                        queue.settle(tid)
                thread = threading.Thread(target=finish_writer)
                thread.start()
                try:
                    queue.delete_task(tid)
                finally:
                    thread.join(timeout=6)
                self.assertTrue(seen.is_set())
                self.assertFalse(stage.exists())
                self.assertFalse(queue.task_path(tid).exists())
                self.assertEqual((published / "keep").read_bytes(), b"model")

    def test_unavailable_disk_keeps_task_record_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repository"
            root.mkdir()
            identity = {"uuid": "test", "relative": "models"}
            files = [hf.manifest_file(entry("model-Q4_K_M.gguf"), "model-Q4_K_M.gguf")]
            with patch.object(queue, "ROOT", Path(tmp) / "state"), \
                    patch.object(queue, "repository_identity", return_value=identity), \
                    patch.object(queue, "mounted_repository", return_value=root) as mount:
                tid = queue.enqueue("author/model", "a" * 40, "Q4_K_M", files, hf.OFFICIAL)
                mount.side_effect = queue.DiskUnavailable("外置磁盘已卸载")
                with self.assertRaises(queue.DiskUnavailable):
                    queue.delete_task(tid)
                self.assertTrue(queue.task_path(tid).exists())
                self.assertEqual(queue.get_task(tid)["state"], "cancelled")

    def test_rpc_defaults_local_only(self):
        config = queue.aria_config(queue.DEFAULTS, "secret")
        self.assertIn("rpc-listen-all=false", config)
        self.assertIn("auto-file-renaming=false", config)
        self.assertIn("continue=true", config)
        self.assertIn("rpc-secret=secret", config)


    def test_bootstrap_failure_falls_back_without_duplicate_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plist = root / "agent.plist"
            def ctl(*args):
                if args[0] == "enable":
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "bootstrap":
                    return subprocess.CompletedProcess(args, 5, "", "Bootstrap failed: 5: Input/output error")
                return subprocess.CompletedProcess(args, 1, "", "not found")
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "agent_path", return_value=plist), \
                    patch.object(queue, "launchctl", side_effect=ctl), \
                    patch.object(queue.shutil, "which", return_value="/opt/homebrew/bin/aria2c"), \
                    patch.object(queue, "start_detached") as detached:
                queue.service_start()
                detached.assert_called_once()
                self.assertFalse(plist.exists())
                self.assertIn("Bootstrap failed: 5", queue.LOG.read_text())
                with queue.lock("worker"):
                    queue.service_start()
                detached.assert_called_once()

    def test_gui_domain_is_preferred_without_spurious_user_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            gui, user = queue.agent_domains()
            target = gui + "/" + queue.AGENT
            registered = set()
            def ctl(*args):
                if args[0] == "print":
                    ok = args[1] == gui or args[1] in registered
                    return subprocess.CompletedProcess(args, 0 if ok else 1, "", "")
                if args == ("enable", target):
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "bootstrap" and args[1] == gui:
                    registered.add(target)
                    return subprocess.CompletedProcess(args, 0, "", "")
                raise AssertionError("unexpected launchctl command: " + str(args))
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "agent_path", return_value=root / "agent.plist"), \
                    patch.object(queue, "launchctl", side_effect=ctl) as launchctl, \
                    patch.object(queue.shutil, "which", return_value="/opt/homebrew/bin/aria2c"), \
                    patch.object(queue, "wait_worker", return_value=True), \
                    patch.object(queue, "start_detached") as detached:
                queue.service_start()
                detached.assert_not_called()
                self.assertIn(gui, queue.LOG.read_text())
                self.assertNotIn("启动失败", queue.LOG.read_text())
                self.assertFalse(any(call.args[:2] == ("bootstrap", user)
                                     for call in launchctl.call_args_list))

    def test_gui_failure_tries_user_without_fallback_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            gui, user = queue.agent_domains()
            registered = set()
            attempts = []
            def ctl(*args):
                if args[0] == "print":
                    return subprocess.CompletedProcess(args, 0 if args[1] == gui or args[1] in registered else 1, "", "")
                if args[0] == "enable":
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "bootstrap":
                    attempts.append(args[1])
                    if args[1] == gui:
                        return subprocess.CompletedProcess(args, 5, "", "GUI bootstrap failed")
                    registered.add(user + "/" + queue.AGENT)
                    return subprocess.CompletedProcess(args, 0, "", "")
                raise AssertionError(str(args))
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "agent_path", return_value=root / "agent.plist"), \
                    patch.object(queue, "launchctl", side_effect=ctl), \
                    patch.object(queue.shutil, "which", return_value="/opt/homebrew/bin/aria2c"), \
                    patch.object(queue, "wait_worker", return_value=True), \
                    patch.object(queue, "start_detached") as detached:
                queue.service_start()
                self.assertEqual(attempts, [gui, user])
                detached.assert_not_called()
                self.assertIn(user, queue.LOG.read_text())
                self.assertNotIn("WARN", queue.LOG.read_text())

    def test_explicit_ssh_to_launchagent_handoff_waits_for_worker_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = root / "state"
            stop_flag = state / "worker.stop"
            gui, _ = queue.agent_domains()
            target = gui + "/" + queue.AGENT
            registered = set()
            running = True
            events = []
            def ctl(*args):
                if args[0] == "print":
                    return subprocess.CompletedProcess(args, 0 if args[1] == gui or args[1] in registered else 1, "", "")
                if args[0] == "enable":
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "bootstrap":
                    self.assertFalse(running)
                    self.assertFalse(stop_flag.exists())
                    self.assertEqual(args[1], gui)
                    registered.add(target)
                    events.append("bootstrap")
                    return subprocess.CompletedProcess(args, 0, "", "")
                raise AssertionError(str(args))
            def wait(running_expected, timeout=10, process=None):
                nonlocal running
                if not running_expected:
                    self.assertTrue(stop_flag.exists())
                    self.assertEqual(timeout, 30)
                    events.append("saved")
                    running = False
                else:
                    self.assertIn(target, registered)
                    running = True
                return True
            with patch.object(queue, "ROOT", state), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "agent_path", return_value=root / "agent.plist"), \
                    patch.object(queue, "launchctl", side_effect=ctl), \
                    patch.object(queue.shutil, "which", return_value="/opt/homebrew/bin/aria2c"), \
                    patch.object(queue, "worker_running", side_effect=lambda: running), \
                    patch.object(queue, "wait_worker", side_effect=wait), \
                    patch.object(queue, "start_detached") as detached:
                queue.prepare()
                manifest = state / "tasks" / "example.json"
                manifest.write_bytes(b"existing task manifest")
                control = root / "example.gguf.aria2"
                control.write_bytes(b"existing resume data")
                queue.service_start()
                self.assertEqual(events, [])
                self.assertFalse(stop_flag.exists())
                queue.service_start(prefer_launchagent=True)
                self.assertEqual(events, ["saved", "bootstrap"])
                self.assertEqual(queue.service_status(), "运行中（LaunchAgent）")
                self.assertEqual(manifest.read_bytes(), b"existing task manifest")
                self.assertEqual(control.read_bytes(), b"existing resume data")
                queue.service_start(prefer_launchagent=True)
                self.assertEqual(events, ["saved", "bootstrap"])
                detached.assert_not_called()

    def test_failed_explicit_handoff_restores_ssh_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = root / "state"
            running = True
            gui, _ = queue.agent_domains()
            def ctl(*args):
                if args == ("print", gui):
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "enable":
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "bootstrap":
                    return subprocess.CompletedProcess(args, 5, "", "Bootstrap failed: 5")
                return subprocess.CompletedProcess(args, 1, "", "not found")
            def wait(running_expected, timeout=10, process=None):
                nonlocal running
                self.assertFalse(running_expected)
                self.assertTrue((state / "worker.stop").exists())
                running = False
                return True
            def detached_start():
                nonlocal running
                self.assertFalse(running)
                self.assertFalse((state / "worker.stop").exists())
                running = True
            with patch.object(queue, "ROOT", state), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "agent_path", return_value=root / "agent.plist"), \
                    patch.object(queue, "launchctl", side_effect=ctl), \
                    patch.object(queue.shutil, "which", return_value="/opt/homebrew/bin/aria2c"), \
                    patch.object(queue, "worker_running", side_effect=lambda: running), \
                    patch.object(queue, "wait_worker", side_effect=wait), \
                    patch.object(queue, "start_detached", side_effect=detached_start) as detached:
                queue.service_start(prefer_launchagent=True)
                detached.assert_called_once()
                self.assertEqual(queue.service_status(), "运行中（SSH 后台）")
                self.assertIn("WARN", queue.LOG.read_text())
                self.assertIn("Bootstrap failed: 5", queue.LOG.read_text())

    def test_handoff_keeps_ssh_worker_when_no_domain_is_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = root / "state"
            with patch.object(queue, "ROOT", state), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "launchctl", return_value=subprocess.CompletedProcess([], 1, "", "")), \
                    patch.object(queue.shutil, "which", return_value="/opt/homebrew/bin/aria2c"), \
                    patch.object(queue, "worker_running", return_value=True), \
                    patch.object(queue, "wait_worker") as wait, \
                    patch.object(queue, "install_agent") as install, \
                    patch.object(queue, "start_detached") as detached:
                queue.service_start(prefer_launchagent=True)
                self.assertFalse((state / "worker.stop").exists())
                wait.assert_not_called()
                install.assert_not_called()
                detached.assert_not_called()
                self.assertIn("保持 SSH 后台运行", queue.LOG.read_text())

    def test_handoff_timeout_does_not_launch_competing_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = root / "state"
            with patch.object(queue, "ROOT", state), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "registered_target", return_value=None), \
                    patch.object(queue, "launchctl", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                    patch.object(queue.shutil, "which", return_value="/opt/homebrew/bin/aria2c"), \
                    patch.object(queue, "worker_running", return_value=True), \
                    patch.object(queue, "wait_worker", return_value=False), \
                    patch.object(queue, "install_agent") as install, \
                    patch.object(queue, "start_detached") as detached:
                with self.assertRaisesRegex(RuntimeError, "未启动第二个 Worker"):
                    queue.service_start(prefer_launchagent=True)
                self.assertTrue((state / "worker.stop").exists())
                install.assert_not_called()
                detached.assert_not_called()

    def test_service_menu_explicit_launchagent_option(self):
        spec = importlib.util.spec_from_file_location("model_download_menu",
            Path(__file__).resolve().parents[1] / "lib/model-download.py")
        menu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(menu)
        with patch.object(queue, "service_status", return_value="运行中（SSH 后台）"), \
                patch.object(menu, "ensure_aria2", return_value=True), \
                patch.object(queue, "service_start") as start, \
                patch("builtins.input", side_effect=["4", "", "0"]):
            menu.service_menu()
            start.assert_called_once_with(prefer_launchagent=True)

    def test_existing_plist_is_rebuilt_when_unloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            plist = root / "agent.plist"
            plist.write_bytes(b"old invalid plist")
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "agent_path", return_value=plist):
                queue.install_agent()
                data = plistlib.loads(plist.read_bytes())
                self.assertEqual(data["ProgramArguments"][0], sys.executable)
                self.assertEqual(data["ProgramArguments"][-1], "--worker")
                self.assertEqual(plist.stat().st_mode & 0o777, 0o600)

    def test_gui_domain_already_registered_no_detached_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = "gui/" + str(os.getuid()) + "/" + queue.AGENT
            def ctl(*args):
                return subprocess.CompletedProcess(args, 0 if args == ("print", target) else 1, "", "")
            with patch.object(queue, "ROOT", root / "state"), \
                    patch.object(queue, "LOG", root / "aria2.log"), \
                    patch.object(queue, "launchctl", side_effect=ctl), \
                    patch.object(queue.shutil, "which", return_value="/opt/homebrew/bin/aria2c"), \
                    patch.object(queue, "wait_worker", return_value=True), \
                    patch.object(queue, "start_detached") as detached:
                queue.service_start()
                detached.assert_not_called()

    def test_detached_worker_starts_and_stops_cooperatively(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            root = home / ".config/ttytools/aria2"
            log = home / "aria2.log"
            with patch.dict(os.environ, {"HOME": str(home)}), \
                    patch.object(queue, "ROOT", root), \
                    patch.object(queue, "LOG", log), \
                    patch.object(queue, "registered_target", return_value=None):
                queue.prepare()
                # No launchctl or aria2 invocation required: queue is empty.
                try:
                    proc = queue.start_detached()
                    self.assertTrue(queue.worker_running())
                    self.assertEqual(queue.service_status(), "运行中（SSH 后台）")
                    self.assertTrue(queue.service_stop())
                    self.assertFalse(queue.worker_running())
                    self.assertEqual(proc.wait(timeout=5), 0)
                    self.assertFalse((root / "worker.stop").exists())
                finally:
                    if queue.worker_running():
                        (root / "worker.stop").touch()
                        queue.wait_worker(False, timeout=10)


    @unittest.skipUnless(shutil.which("aria2c"), "aria2c not installed")
    def test_real_aria2_download_promotes_complete_shards(self):
        import functools
        import http.server
        import socket
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root, remote = base / "repository", base / "remote"
            root.mkdir()
            remote.mkdir()
            names = [f"model-Q4_K_M-{i:05d}-of-00002.gguf" for i in (1, 2)]
            for i, name in enumerate(names):
                (remote / name).write_bytes((f"weights-{i}" * 1000).encode())
            files = [hf.manifest_file(entry(name, (remote / name).read_bytes()), name)
                     for name in names]
            handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(remote))
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                identity = {"uuid": "test", "relative": "models"}
                cfg = dict(queue.DEFAULTS, port=port)
                with patch.object(queue, "ROOT", base / "state"), \
                        patch.object(queue, "repository_identity", return_value=identity), \
                        patch.object(queue, "mounted_repository", return_value=root), \
                        patch.object(queue, "settings", return_value=cfg), \
                        patch.object(hf, "token", return_value=""), \
                        patch.object(hf, "resolve_url", side_effect=lambda base, repo, rev, name: f"http://127.0.0.1:{server.server_port}/{name}"):
                    tid = queue.enqueue("author/model", "a"*40, "Q4_K_M", files, hf.OFFICIAL)
                    queue.run_task(queue.get_task(tid))
                    self.assertEqual(queue.get_task(tid)["state"], "complete")
                    dest = root / "author/model/Q4_K_M"
                    self.assertTrue(queue.verify_directory(dest, files))
                    self.assertFalse(queue.staging(root, queue.get_task(tid)).exists())
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
