#!/usr/bin/env python3
import importlib.util
import json
import tempfile
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "lib" / "model-publish.py"
sys.path.insert(0, str(MODULE_PATH.parent))
SPEC = importlib.util.spec_from_file_location("model_publish", MODULE_PATH)
model_publish = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(model_publish)


class ModelPublishTests(unittest.TestCase):
    @staticmethod
    def make_image_model(folder):
        for component in ("transformer", "vae", "text_encoder"):
            directory = folder / component
            directory.mkdir(parents=True)
            (directory / "model.safetensors").write_bytes(b"weights")
            (directory / "config.json").write_text('{"model_type": "test"}')
        (folder / "tokenizer").mkdir()
        (folder / "tokenizer/tokenizer.json").write_text("{}")

    def test_image_model_is_listed_and_copyable_but_excluded_from_splash(self):
        from contextlib import redirect_stdout
        from io import StringIO

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo, local = base / "repo", base / "local"
            image = repo / "owner/pipeline/IMAGE-Q8"
            self.make_image_model(image)
            (image / "config.json").write_text('{"model_type":"dflash"}')
            with patch.object(model_publish.shutil, "which", return_value=None):
                copied = model_publish.copy_quantization(image, repo, local)
            self.assertEqual(copied, local / image.relative_to(repo))
            output = StringIO()
            with patch.object(model_publish, "local_models_dir", return_value=local), \
                    patch.object(model_publish, "active_repository", return_value=repo), \
                    patch.object(model_publish, "select_number") as select, \
                    redirect_stdout(output):
                self.assertEqual(model_publish.show_repo_models(repo), [image.parent])
                model_publish.check_repository_models()
                model_publish.publish_model(base / "start-splash.sh")
            select.assert_not_called()
            self.assertEqual(output.getvalue().count("图片生成 · IMAGE-Q8"), 2)
            self.assertIn("[已装载 1/1]", output.getvalue())
            self.assertIn("[正常] owner/pipeline", output.getvalue())
            self.assertEqual(model_publish.available_quantizations(local, repo), [])
            self.assertEqual(model_publish.dependencies.available_drafts(repo), [])
            for root in (repo, local, image, image / "text_encoder"):
                self.assertEqual(model_publish.scan_targets(root), [])

    def test_image_integrity_includes_nested_index_and_partial_images_are_not_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            image = root / "owner/pipeline/IMAGE"
            self.make_image_model(image)
            index = image / "transformer/model.safetensors.index.json"
            index.write_text('{"weight_map":{"x":"missing.safetensors"}}')
            issues = model_publish.check_model_folder(image)
            self.assertTrue(any("missing.safetensors" in issue for issue in issues), issues)
            partial = root / "owner/pipeline/IMAGE-Q4"
            partial.mkdir()
            (image / "text_encoder").rename(partial / "text_encoder")
            self.assertFalse(model_publish.valid_quantization(partial))
            for stage in (root / ".ttytools-downloads/task", partial.parent / ".repair-IMAGE-Q4"):
                encoder = stage / "text_encoder"
                encoder.mkdir(parents=True)
                (encoder / "model.safetensors").write_bytes(b"partial")
                (encoder / "config.json").write_text('{"model_type":"test"}')
            self.assertEqual(model_publish.scan_targets(root), [])
            self.assertEqual(model_publish.available_quantizations(root, None), [])

    def test_unmarked_image_layout_does_not_hide_a_sibling_language_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            image = root / "owner/mixed/custom"
            self.make_image_model(image)
            llm = image.parent / "MLX"
            llm.mkdir()
            (llm / "model.safetensors").write_bytes(b"weights")
            (llm / "config.json").write_text('{"model_type":"test"}')
            self.assertEqual(model_publish.check_model_folder(image), [])
            self.assertEqual([t["path"] for t in model_publish.scan_targets(root)], [str(llm)])
            self.assertEqual([row[0] for row in model_publish.available_quantizations(root, None)],
                             [llm.relative_to(root)])

    def test_shared_library_and_staging_are_never_splash_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            gguf = repo / "Image/diffusion_models/demo.gguf"
            gguf.parent.mkdir(parents=True)
            gguf.write_bytes(b"weights")
            encoder = repo / "Image/text_encoders/clip"
            encoder.mkdir(parents=True)
            (encoder / "config.json").write_text('{"model_type":"test"}')
            (encoder / "model.safetensors").write_bytes(b"weights")
            stage = repo / ".ttytools-downloads/task"
            stage.mkdir(parents=True)
            (stage / "pending.gguf").write_bytes(b"pending")
            alias = repo / "shortcut.gguf"
            alias.symlink_to(gguf)
            for path in (repo, gguf.parent, gguf, alias, encoder, stage, stage / "pending.gguf"):
                self.assertEqual(model_publish.scan_targets(path), [], path)
            self.assertEqual(model_publish.model_directories(repo), [])
            self.assertEqual(model_publish.available_quantizations(repo, None), [])
            self.assertEqual(model_publish.check_model_folder(stage), [])
            legacy = repo / "author/omni/Q4_K_M"
            legacy.mkdir(parents=True)
            (legacy / "qwen-image-2.1-omni-v0.2-Q4_K_M.gguf").write_bytes(b"weight")
            self.assertEqual(model_publish.available_quantizations(repo, None), [])
            self.assertEqual(model_publish.scan_targets(repo), [])

    def test_internal_model_available_without_external_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            version = root / "author/model/Q4_K_M"
            version.mkdir(parents=True)
            (version / "model-Q4_K_M.gguf").write_bytes(b"weights")
            rows = model_publish.available_quantizations(root, None)
            self.assertEqual(rows[0][3], "仅内置")
            with patch.object(model_publish, "local_models_dir", return_value=root), \
                    patch.object(model_publish, "active_repository", side_effect=RuntimeError("offline")), \
                    patch("builtins.input", return_value="1"), \
                    patch.object(model_publish, "launch_model") as launch:
                model_publish.publish_model(root / "start-splash.sh")
                launch.assert_called_once()
                self.assertTrue(str(launch.call_args.args[0]["path"]).startswith(str(version)))

    def test_resume_staging_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo, local = base / "repo", base / "local"
            src = repo / "author/model/Q4_K_M"
            src.mkdir(parents=True)
            (src / "model-Q4_K_M.gguf").write_bytes(b"complete weights")
            stage = local / "author/model/.incoming-Q4_K_M"
            stage.mkdir(parents=True)
            (stage / "model-Q4_K_M.gguf").write_bytes(b"partial")
            with patch.object(model_publish.shutil, "which", return_value=None):
                dst = model_publish.copy_quantization(src, repo, local)
            self.assertEqual(dst, local / "author/model/Q4_K_M")
            self.assertEqual((dst / "model-Q4_K_M.gguf").read_bytes(), b"complete weights")
            self.assertFalse(stage.exists())


    def test_clean_splash_cache_preserves_repositories_and_symlink_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            cache, local, external = root / "cache", root / "local", root / "external"
            for directory in (cache, local, external):
                directory.mkdir()
            original = local / "model.gguf"
            original.write_bytes(b"keep")
            (cache / "link").symlink_to(original)
            (cache / ".resolved").mkdir()
            (cache / ".resolved" / "weights").write_bytes(b"cached")
            with patch.object(model_publish, "splash_cache_dir", return_value=cache), \
                    patch.object(model_publish, "local_models_dir", return_value=local), \
                    patch.object(model_publish, "repository_path", return_value=external), \
                    patch.object(model_publish, "ensure_splash_cache_idle"), \
                    patch.object(model_publish.splash_process, "stop_splash") as stop, \
                    patch("builtins.input", return_value="y"):
                model_publish.clean_splash_cache()
            stop.assert_called_once()
            self.assertEqual(list(cache.iterdir()), [])
            self.assertEqual(original.read_bytes(), b"keep")
            self.assertTrue(external.is_dir())

    def test_clean_cache_refuses_overlap_or_running_splash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            cache = root / "cache"
            cache.mkdir()
            weights = cache / "weights"
            weights.write_bytes(b"keep")
            with patch.object(model_publish, "splash_cache_dir", return_value=cache), \
                    patch.object(model_publish, "repository_path", return_value=None), \
                    patch.object(model_publish, "local_models_dir", return_value=cache / "models"), \
                    patch("builtins.input", return_value="y"):
                model_publish.clean_splash_cache()
            self.assertTrue(weights.exists())
            with patch.object(model_publish, "splash_cache_dir", return_value=cache), \
                    patch.object(model_publish, "repository_path", return_value=None), \
                    patch.object(model_publish, "local_models_dir", return_value=root / "local"), \
                    patch.object(model_publish.splash_process, "stop_splash"), \
                    patch.object(model_publish, "ensure_splash_cache_idle", side_effect=RuntimeError("busy")), \
                    patch("builtins.input", return_value="y"):
                model_publish.clean_splash_cache()
            self.assertTrue(weights.exists())

    def test_cleanup_and_uninstall_require_affirmative_confirmation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            cache, local, external = root / "cache", root / "local", root / "external"
            cache.mkdir()
            (cache / "cached.gguf").write_bytes(b"cached")
            relative = Path("author/model/Q4_K_M")
            for base in (local, external):
                version = base / relative
                version.mkdir(parents=True)
                (version / "model-Q4_K_M.gguf").write_bytes(b"weights")
            with patch.object(model_publish, "splash_cache_dir", return_value=cache), \
                    patch.object(model_publish, "local_models_dir", return_value=local), \
                    patch.object(model_publish, "repository_path", return_value=external), \
                    patch.object(model_publish, "active_repository", return_value=external), \
                    patch.object(model_publish, "process_uses_path", return_value=False), \
                    patch.object(model_publish, "ensure_splash_cache_idle"), \
                    patch.object(model_publish.splash_process, "stop_splash") as stop:
                for answer in ("", "n", "CLEAN"):
                    with patch("builtins.input", return_value=answer):
                        model_publish.clean_splash_cache()
                    self.assertTrue((cache / "cached.gguf").exists())
                stop.assert_not_called()
                with patch("builtins.input", side_effect=["1", "n"]):
                    model_publish.uninstall_model()
                self.assertTrue((local / relative).exists())
                with patch("builtins.input", side_effect=["1", "y"]):
                    model_publish.uninstall_model()
                self.assertFalse((local / relative).exists())
                self.assertTrue((external / relative / "model-Q4_K_M.gguf").exists())

    def test_uninstall_labels_both_types_and_removes_only_the_selected_local_version(self):
        from contextlib import redirect_stdout
        from io import StringIO

        language = Path("author/chat/Q4_K_M")
        image = Path("mflux-community/flux2-klein-4b-mflux-q8/IMAGE-Q8")
        for choice, selected, other in (("1", language, image), ("2", image, language)):
            with self.subTest(choice=choice), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                local, repo = base / "local", base / "repo"
                for root in (local, repo):
                    (root / language).mkdir(parents=True)
                    (root / language / "chat-Q4_K_M.gguf").write_bytes(b"weights")
                    (root / language / "mmproj.gguf").write_bytes(b"projector")
                    self.make_image_model(root / image)
                output = StringIO()
                with patch.object(model_publish, "local_models_dir", return_value=local), \
                        patch.object(model_publish, "active_repository", return_value=repo), \
                        patch.object(model_publish, "process_uses_path", return_value=False), \
                        patch("mflux_menu.current_token", return_value=None), \
                        patch("builtins.input", side_effect=[choice, "y"]), redirect_stdout(output):
                    model_publish.uninstall_model()
                lines = output.getvalue().splitlines()
                for relative, label in ((language, "语言模型"), (image, "视觉模型")):
                    self.assertTrue(any(str(relative) in row and label in row for row in lines), lines)
                    self.assertTrue(model_publish.valid_quantization(repo / relative))
                self.assertFalse((local / selected).exists())
                self.assertTrue(model_publish.is_loaded(repo / other, local / other))

    def test_uninstall_preserves_unique_or_different_image_weights(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            local, repo = base / "local", base / "repo"
            image = Path("mflux-community/flux2-klein-4b-mflux-q8/IMAGE-Q8")
            weights = image / "transformer/model.safetensors"
            self.make_image_model(local / image)
            repo.mkdir()
            with patch.object(model_publish, "local_models_dir", return_value=local), \
                    patch.object(model_publish, "active_repository", return_value=repo), \
                    patch.object(model_publish, "process_uses_path", return_value=False), \
                    patch("mflux_menu.current_token", return_value=None):
                with patch("builtins.input") as ask:
                    model_publish.uninstall_model()
                ask.assert_not_called()
                self.assertEqual((local / weights).read_bytes(), b"weights")
                self.make_image_model(repo / image)
                (repo / weights).write_bytes(b"changed")  # Same size, different content.
                with patch("builtins.input", side_effect=["1", "y"]):
                    model_publish.uninstall_model()
                self.assertEqual((local / weights).read_bytes(), b"weights")
                self.assertEqual((repo / weights).read_bytes(), b"changed")

    def test_uninstall_keeps_local_copy_on_ps_failure_or_external_disconnect(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            local, repo = base / "local", base / "repo"
            version = Path("author/model/Q4")
            for root in (local, repo):
                (root / version).mkdir(parents=True)
                (root / version / "model.gguf").write_bytes(b"weights")
            with patch.object(model_publish, "local_models_dir", return_value=local), \
                    patch.object(model_publish, "active_repository", return_value=repo), \
                    patch("builtins.input", side_effect=lambda prompt: "y" if "[y/N]" in prompt else "1"):
                for failure in (OSError(), model_publish.subprocess.CompletedProcess([], 1, stdout="")):
                    with patch.object(model_publish.subprocess, "run", side_effect=[failure]):
                        model_publish.uninstall_model()
                    self.assertTrue((local / version / "model.gguf").exists())

                def disconnect(at):
                    for check in range(1, 4):
                        if check == at:
                            (repo / version).rename(repo / "offline")
                        yield False

                for check in (2, 3):  # Before content comparison, or just before deletion.
                    with patch.object(model_publish, "process_uses_path", side_effect=disconnect(check)):
                        model_publish.uninstall_model()
                    self.assertTrue((local / version / "model.gguf").exists())
                    (repo / "offline").rename(repo / version)

    def test_cache_retained_when_splash_shutdown_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            cache = root / "cache"
            cache.mkdir()
            weights = cache / "weights"
            weights.write_bytes(b"keep")
            with patch.object(model_publish, "splash_cache_dir", return_value=cache), \
                    patch.object(model_publish, "repository_path", return_value=None), \
                    patch.object(model_publish, "local_models_dir", return_value=root / "local"), \
                    patch.object(model_publish.splash_process, "stop_splash", side_effect=RuntimeError("busy")), \
                    patch.object(model_publish, "ensure_splash_cache_idle") as idle, \
                    patch("builtins.input", return_value="y"):
                model_publish.clean_splash_cache()
                idle.assert_not_called()
            self.assertTrue(weights.exists())

    def test_splash_shutdown_escalates_only_identified_process(self):
        import os
        import signal
        proc = model_publish.splash_process
        identity = (os.getuid(), "/Applications/Splash.app/Contents/MacOS/Splash", "Splash")
        alive = {12345: identity}
        signals = []

        def send(pid, sig):
            signals.append((pid, sig))
            if sig == signal.SIGKILL:
                alive.clear()

        with patch.object(proc, "list_processes", side_effect=lambda: dict(alive)), \
                patch.object(proc.os, "kill", side_effect=send), \
                patch.object(proc.time, "sleep"), \
                patch.object(proc.time, "monotonic", side_effect=[0, 4, 4, 4]):
            proc.stop_splash()
        self.assertEqual(signals, [(12345, signal.SIGTERM), (12345, signal.SIGKILL)])

    def test_splash_process_matching_ignores_unrelated_arguments(self):
        proc = model_publish.splash_process
        self.assertTrue(proc.is_splash_process("/Applications/Splash.app/Contents/MacOS/Splash", "Splash"))
        self.assertTrue(proc.is_splash_process("/opt/homebrew/bin/splash", "splash serve"))
        self.assertTrue(proc.is_splash_process("/usr/bin/python3", "/usr/bin/python3 /Users/test/Library/Application Support/Splash/install/launcher.py serve --port 8000"))
        self.assertFalse(proc.is_splash_process("/bin/cat", "cat /Applications/Splash.app/Contents/Info.plist"))
        self.assertFalse(proc.is_splash_process("/usr/bin/python3", "python3 unrelated.py --model splash"))

    def test_splash_detects_pre_listener_port_instance(self):
        import os
        proc = model_publish.splash_process
        with patch.object(proc, "list_processes", return_value={
                12345: (os.getuid(), "/usr/bin/python3", "python3 /Splash/install/launcher.py serve --port 8000"),
                12346: (os.getuid(), "/usr/bin/python3", "python3 -m server.server --serve-record /x/serve-8001.json"),
                12347: (os.getuid() + 1, "/usr/bin/splash", "splash serve --port 8002")}):
            self.assertTrue(proc.has_port_instance(8000))
            self.assertTrue(proc.has_port_instance(8001))
            self.assertFalse(proc.has_port_instance(8002))
            self.assertFalse(proc.has_port_instance(80))

    def test_already_repaired_visual_model_launches_without_repeat_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            local, repo = base / "local", base / "repo"
            relative = Path("author/model/Q4_K_M")
            dest, source = local / relative, repo / relative
            dest.mkdir(parents=True)
            source.mkdir(parents=True)
            (dest / "model-Q4_K_M.gguf").write_bytes(b"weights")
            (source / "mmproj-f16.gguf").write_bytes(b"visual")
            self.assertEqual(model_publish.available_quantizations(local, repo)[0][3], "待补视觉文件")
            (dest / "mmproj-f16.gguf").write_bytes(b"visual")
            self.assertEqual(model_publish.available_quantizations(local, repo)[0][3], "已装载")
            with patch.object(model_publish, "local_models_dir", return_value=local), \
                    patch.object(model_publish, "active_repository", return_value=repo), \
                    patch("builtins.input", side_effect=["1"]), \
                    patch.object(model_publish, "launch_model") as launch:
                model_publish.publish_model(base / "start-splash.sh")
                launch.assert_called_once()

    def test_repair_checks_existing_shards_only_when_adding_weights(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(model_publish, "process_uses_path", return_value=False):
            base = Path(tmp).resolve()
            repo, local = base / "repo", base / "local"
            src, dst = repo / "author/model/Q4", local / "author/model/Q4"
            src.mkdir(parents=True)
            dst.mkdir(parents=True)
            first, second = "model-00001-of-00002.gguf", "model-00002-of-00002.gguf"
            (src / first).write_bytes(b"new")
            (src / second).write_bytes(b"two")
            (dst / first).write_bytes(b"old")
            with self.assertRaisesRegex(ValueError, "已有分片"):
                model_publish.complete_quantization(src, repo, local)
            self.assertFalse((dst / second).exists())
            (dst / first).write_bytes(b"new")
            self.assertEqual(model_publish.complete_quantization(src, repo, local), dst)
            (src / "mmproj.gguf").write_bytes(b"visual")
            with patch.object(model_publish.filecmp, "cmp", wraps=model_publish.filecmp.cmp) as compare:
                self.assertEqual(model_publish.complete_quantization(src, repo, local), dst)
                self.assertEqual([call.args[0].name for call in compare.call_args_list], ["mmproj.gguf"])

    def test_overwrite_rolls_back_on_interrupt_and_recovers_crash_backup(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            local, repo = base / "local", base / "repo"
            relative = Path("author/model/Q4_K_M")
            dest, source = local / relative, repo / relative
            dest.mkdir(parents=True)
            source.mkdir(parents=True)
            name = "model-Q4_K_M.gguf"
            (dest / name).write_bytes(b"old")
            (source / name).write_bytes(b"new weights")
            backup = dest.parent / (".backup-" + dest.name)
            actual_rename = os.rename
            def interrupted(src, dst):
                if Path(src).name.startswith(".incoming-"):
                    raise KeyboardInterrupt
                actual_rename(src, dst)
            with patch.object(model_publish.shutil, "which", return_value=None), \
                    patch.object(model_publish, "process_uses_path", return_value=False), \
                    patch.object(model_publish.os, "rename", side_effect=interrupted):
                self.assertIsNone(model_publish.copy_quantization(source, repo, local, overwrite=True))
            self.assertEqual((dest / name).read_bytes(), b"old")
            self.assertFalse(backup.exists())
            # Simulate an interruption that could not run the rollback handler.
            actual_rename(dest, backup)
            with patch.object(model_publish.shutil, "which", return_value=None), \
                    patch.object(model_publish, "process_uses_path", return_value=False):
                self.assertEqual(model_publish.copy_quantization(source, repo, local, overwrite=True), dest)
            self.assertEqual((dest / name).read_bytes(), b"new weights")
            self.assertFalse(backup.exists())

    def test_repository_default_path_is_the_external_model_disk_location(self):
        self.assertEqual(
            model_publish.DEFAULT_REPOSITORY_PATH,
            Path("/Volumes/爱国者1T/models"),
        )
        self.assertEqual(model_publish.DEFAULT_REPOSITORY_VOLUME_NAME, "爱国者1T")

    def test_ask_path_selects_and_persists_mounted_default_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            default_path = Path(temporary) / "models"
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
            repository = mount_root / "models"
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
            repository = mount_root / "models"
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

    def test_invalid_mlx_metadata_cannot_replace_local_weights(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(model_publish, "process_uses_path", return_value=False):
            base = Path(tmp).resolve()
            repo, local = base / "repo", base / "local"
            src, dst = repo / "author/model/MLX", local / "author/model/MLX"
            config = '{"model_type":"test"}'
            for folder in (src, dst):
                folder.mkdir(parents=True)
                (folder / "config.json").write_text(config)
                (folder / "model.safetensors").write_bytes(b"new" if folder == src else b"old")
            for broken in ("{", "[]", "{}"):
                (src / "config.json").write_text(broken)
                self.assertFalse(model_publish.valid_quantization(src))
            self.assertIsNone(model_publish.copy_quantization(src, repo, local, overwrite=True))
            self.assertEqual((dst / "model.safetensors").read_bytes(), b"old")
            (src / "config.json").write_text(config)
            index = src / "model.safetensors.index.json"
            for broken in ("[]", "{}", '{"weight_map":[]}', '{"weight_map":{"x":1}}',
                           '{"weight_map":{"x":"missing.safetensors"}}'):
                index.write_text(broken)
                self.assertFalse(model_publish.valid_quantization(src))
            index.write_text('{"weight_map":{"x":"model.safetensors"}}')
            self.assertTrue(model_publish.valid_quantization(src))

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


    def test_local_directory_configuration_and_overlap(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            repo = base / "repository"
            repo.mkdir()
            config = base / "local.path"
            local = base / "local"
            with patch.object(model_publish, "LOCAL_MODELS_CONFIG", config), \
                    patch.object(model_publish, "repository_path", return_value=repo):
                model_publish.save_local_models_dir(local)
                self.assertEqual(model_publish.local_models_dir(), local)
                self.assertTrue(local.is_dir())
                with self.assertRaises(ValueError):
                    model_publish.save_local_models_dir(repo / "nested")
                self.assertEqual(model_publish.local_models_dir(), local)

    def test_saved_custom_repository_is_remounted(self):
        saved = Path("/Volumes/CustomSSD/models")
        mounted = Path("/Volumes/CustomSSD 1/models")
        with patch.object(model_publish.sys, "platform", "linux"), \
                patch.object(model_publish, "repository_path", return_value=saved), \
                patch.object(model_publish, "local_models_dir", return_value=Path("/tmp/local")), \
                patch.object(Path, "is_dir", return_value=False), \
                patch.object(model_publish, "resolve_volume_repository", return_value=mounted) as mount:
            self.assertEqual(model_publish.active_repository(), mounted)
            mount.assert_called_once_with("CustomSSD", Path("models"))

    def test_model_list_orders_full_partial_and_unloaded_by_author_and_model(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import shutil
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            repo, local = base / "repo", base / "local"
            for author, model, variants in [
                ("a", "Same", ("Q4", "Q8")),
                ("z", "Same", ("Q4", "Q8")),
                ("b", "Same", ("Q4",)),
            ]:
                for quant in variants:
                    version = repo / author / model / quant
                    version.mkdir(parents=True)
                    (version / "model.gguf").write_bytes(b"weights")
            shutil.copytree(repo / "z", local / "z")
            shutil.copytree(repo / "b" / "Same" / "Q4", local / "b" / "Same" / "Q4")
            # Add an unloaded version to b to exercise the partial state.
            version = repo / "b" / "Same" / "Q8"
            version.mkdir()
            (version / "model.gguf").write_bytes(b"weights")
            output = StringIO()
            with patch.object(model_publish, "local_models_dir", return_value=local):
                with redirect_stdout(output):
                    rows = model_publish.show_repo_models(repo)
            self.assertEqual([str(row.relative_to(repo)) for row in rows],
                             ["z/Same", "b/Same", "a/Same"])
            self.assertIn("[已装载 2/2]", output.getvalue())
            self.assertIn("[部分装载 1/2]", output.getvalue())
            self.assertIn("[未装载 0/2]", output.getvalue())

    def test_copy_only_selected_quantization_and_verify_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            repo, local = base / "repo", base / "local"
            for quant in ("Q4", "Q8"):
                version = repo / "author" / "Model" / quant
                version.mkdir(parents=True)
                for shard in (1, 2):
                    (version / f"model-{shard:05d}-of-00002.gguf").write_bytes(b"weights")
            source = repo / "author" / "Model" / "Q8"
            with patch.object(model_publish.shutil, "which", return_value=None):
                destination = model_publish.copy_quantization(source, repo, local)
            self.assertEqual(destination, local / "author" / "Model" / "Q8")
            self.assertTrue(model_publish.is_loaded(source, destination))
            self.assertFalse((local / "author" / "Model" / "Q4").exists())
            (destination / "model-00002-of-00002.gguf").unlink()
            self.assertFalse(model_publish.is_loaded(source, destination))
            self.assertIsNone(model_publish.copy_quantization(source, repo, local))
            self.assertTrue((source / "model-00002-of-00002.gguf").exists())

    def test_same_name_different_author_does_not_match(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            repo, local = base / "repo", base / "local"
            source = repo / "author-a" / "Same" / "Q4"
            other = local / "author-b" / "Same" / "Q4"
            for folder in (source, other):
                folder.mkdir(parents=True)
                (folder / "model.gguf").write_bytes(b"weights")
            self.assertEqual(model_publish.quantization_entries(source.parent, repo, local),
                             [(source, False)])


    def test_saved_volume_uuid_takes_priority_over_mount_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "model-repository.path"
            saved = Path("/Volumes/SSD/models")
            config.write_text(str(saved) + "\n", encoding="utf-8")
            config.with_suffix(".volume.json").write_text(json.dumps({
                "saved_path": str(saved), "uuid": "A-B-C",
                "name": "SSD", "relative": "models",
            }), encoding="utf-8")
            info = {"VolumeUUID": "A-B-C", "Internal": False, "DeviceIdentifier": "disk4s2"}
            mounted = Path("/Volumes/SSD 1/models")
            with patch.object(model_publish, "REPOSITORY_CONFIG", config), \
                    patch.object(model_publish.sys, "platform", "darwin"), \
                    patch.object(model_publish, "local_models_dir", return_value=Path("/tmp/local")), \
                    patch.object(model_publish, "diskutil_plist", return_value=info) as disk, \
                    patch.object(model_publish, "resolve_volume_repository", return_value=mounted) as mount:
                self.assertEqual(model_publish.active_repository(), mounted)
                disk.assert_called_once_with("info", "-plist", "A-B-C")
                mount.assert_called_once_with("SSD", Path("models"), info)

    def test_incomplete_version_is_not_counted_as_loaded(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            repo, local = base / "repo", base / "local"
            source = repo / "author" / "Model" / "Q8"
            source.mkdir(parents=True)
            (source / "model-00001-of-00002.gguf").write_bytes(b"weights")
            self.assertEqual(model_publish.quantization_entries(source.parent, repo, local),
                             [(source, False)])
            self.assertFalse(model_publish.valid_quantization(source))


if __name__ == "__main__":
    unittest.main(verbosity=2)
