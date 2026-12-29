"""Offline checks for the model management entry, lifecycle and request validation."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))
import mflux_menu as menu
import mflux_service as service
import model_repository


class MenuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        stdout = redirect_stdout(io.StringIO())
        self.out = stdout.__enter__()
        self.addCleanup(stdout.__exit__, None, None, None)

    def test_model_management_routes_splash_and_mflux_separately(self):
        publish = model_repository.repository_module()
        with patch.object(sys, "platform", "darwin"), patch.object(sys, "argv", ["model-publish.py"]), \
                patch("builtins.input", side_effect=["4", "5", "3", "0", "0"]), \
                patch.object(publish, "splash_service_menu") as splash, patch.object(menu, "status") as status:
            self.assertEqual(publish.main(), 0)
        splash.assert_called_once()
        status.assert_called_once()
        self.assertIn("5. MFLUX 服务管理", self.out.getvalue())
        self.assertIn("127.0.0.1:8001", self.out.getvalue())

    def test_stale_token_does_not_authorize_requests_to_another_program(self):
        token = self.root / "token"
        token.write_text("old")
        with patch.object(service, "TOKEN_FILE", token), patch.object(menu, "port_in_use", return_value=True), \
                patch.object(menu.http.client, "HTTPConnection") as connect, patch.object(menu.subprocess, "Popen") as launch:
            self.assertIsNone(menu.current_token())
            with self.assertRaisesRegex(RuntimeError, "占用"):
                menu.start()
            self.assertTrue(menu.stop())
            connect.assert_not_called()
            launch.assert_not_called()

    def test_cancel_restart_preserves_the_service(self):
        with patch.object(menu, "current_token", return_value="live"), patch.object(menu, "start") as start, \
                patch.object(menu, "request", return_value={"jobs": [{"state": "running"}]}) as request, \
                patch("builtins.input", return_value="n"):
            menu.restart()
            request.assert_called_once_with("/status")
            start.assert_not_called()

    def test_dsh_enable_uses_only_ssh_host_and_shows_generated_key_once(self):
        config = {"host": "192.168.1.7"}
        generated = "generated-key-for-first-launch-abcdefghijk"
        with patch.dict(menu.os.environ, SSH_CONNECTION="192.168.1.8 54321 192.168.1.7 22"), \
                patch.object(menu, "start") as start, \
                patch.object(menu.getpass, "getpass", return_value=""), \
                patch.object(menu.secrets, "token_urlsafe", return_value=generated) as generate, \
                patch.object(menu, "request", side_effect=[{"dsh": None}, config, {"dsh": config}, config]) as api, \
                patch("builtins.input", side_effect=["8", "1", "", "Y", "2", "0", "0"]):
            menu.mflux_service_menu()
        start.assert_called_once_with()
        generate.assert_called_once_with(32)
        self.assertEqual(api.call_args_list, [call("/status"), call("/dsh", dict(config, key=generated)),
                                              call("/status"), call("/dsh")])
        self.assertNotIn("192.168.1.8", self.out.getvalue())
        self.assertEqual(self.out.getvalue().count(generated), 1)
        for text in ("8. DSH 局域网接入", "HTTP 明文", "OpenAI Chat Completions",
                     "http://192.168.1.7:8001/v1", "画图：", "请勿外传"):
            self.assertIn(text, self.out.getvalue())

    def test_dsh_manual_key_hidden_on_recovery_and_cancel_does_not_prompt_for_key(self):
        config = {"host": "10.0.0.2"}
        key = "manual-api-key-never-print"
        state = {"dsh": None, "dsh_error": "地址已更改"}
        with patch.dict(menu.os.environ, SSH_CONNECTION="::1 54321 ::1 22"), \
                patch.object(menu, "start"), \
                patch.object(menu.getpass, "getpass", return_value=key) as prompt, \
                patch.object(menu, "request", side_effect=[state, state, config]) as api, \
                patch("builtins.input", side_effect=["1", "10.0.0.2", "", "1", "10.0.0.2", "y", "0"]):
            menu.dsh_menu()
        prompt.assert_called_once()
        self.assertEqual(api.call_args_list, [call("/status"), call("/status"), call("/dsh", dict(config, key=key))])
        self.assertIn("地址已更改", self.out.getvalue())
        self.assertNotIn(key, self.out.getvalue())

    def test_dsh_no_echo_fallback_or_key_on_failure(self):
        config = {"host": "10.0.0.2"}
        with patch.object(menu, "request") as api, \
                patch.object(menu.getpass, "getpass", side_effect=menu.getpass.GetPassWarning):
            with self.assertRaisesRegex(RuntimeError, "隐藏密钥"):
                menu.configure_dsh(config)
            api.assert_not_called()
        with patch.object(menu, "dsh_host", return_value=config["host"]), \
                patch.object(menu, "request", side_effect=RuntimeError("连接失败")), \
                patch.object(menu.getpass, "getpass", return_value=""), \
                patch.object(menu.secrets, "token_urlsafe", return_value="failed-generated-key"):
            with self.assertRaisesRegex(RuntimeError, "连接失败"):
                menu.configure_dsh(None)
            self.assertNotIn("failed-generated-key", self.out.getvalue())

    def test_dsh_old_service_requires_manual_restart(self):
        with patch.object(menu, "start"), patch.object(menu, "request", return_value={"jobs": []}) as api, \
                patch("builtins.input", side_effect=["1"]):
            menu.dsh_menu()
        api.assert_called_once_with("/status")
        self.assertIn("7. 重启 MFLUX", self.out.getvalue())

    def test_dsh_rejects_wildcard_binding_and_returns_to_service_menu(self):
        with patch.object(menu, "start"), patch.object(menu, "request", return_value={"dsh": None}) as api, \
                patch("builtins.input", side_effect=["8", "1", "0.0.0.0", "0"]):
            menu.mflux_service_menu()
        api.assert_called_once_with("/status")
        self.assertIn("MFLUX 操作失败", self.out.getvalue())

    def test_disable_saved_dsh_without_restarting_a_stopped_service(self):
        config = self.root / "dsh.json"
        config.write_text("{}")
        with patch.object(menu, "current_token", return_value=None), patch.object(menu, "start") as start, \
                patch.object(menu, "request") as api, patch("mflux_dsh.CONFIG", config), \
                patch("image_engine.MFLUX_CAPABLE", self.root / "serial.lock"), \
                patch("builtins.input", side_effect=["3", "n", "3", "y", "0"]):
            menu.dsh_menu()
        start.assert_not_called()
        api.assert_not_called()
        self.assertFalse(config.exists())

    def test_dsh_preserve_or_rotate_hidden_key_and_revoke_requires_confirmation(self):
        config = {"host": "10.0.0.2"}
        new = "rotate-key-without-echo"
        state = {"pid": 23, "jobs": [], "dsh": config}
        with patch.object(menu, "current_token", return_value="admin-secret"), patch.object(menu, "start"), \
                patch.object(menu.getpass, "getpass", side_effect=["", new]), \
                patch.object(menu, "request", side_effect=[state, state, state, config, state, state, {}]) as api, \
                patch("builtins.input", side_effect=["1", "1", "3", "n", "3", "y", "0"]):
            menu.status()
            menu.dsh_menu()
        self.assertEqual(api.call_args_list, [call("/status"), call("/status"), call("/status"),
                                              call("/dsh", dict(config, key=new)),
                                              call("/status"), call("/status"), call("/dsh", {"enabled": False})])
        self.assertNotIn("admin-secret", self.out.getvalue())
        self.assertNotIn(new, self.out.getvalue())
        self.assertIn("已沿用原密钥", self.out.getvalue())
        self.assertIn("原密钥已作废", self.out.getvalue())

    def test_publication_rejects_external_fallback_for_the_same_model_id(self):
        local = self.root / "model" / "IMAGE-Q8"
        result = {"models": [{"id": "model", "path": "/other/model/IMAGE-Q8"}]}
        with patch.object(menu, "start"), patch.object(menu, "request", return_value=result), \
                patch("builtins.input") as ask:
            with self.assertRaisesRegex(RuntimeError, "未识别"):
                menu.publish(local)
            ask.assert_not_called()

    def test_busy_check_distinguishes_model_and_state_and_requires_valid_status(self):
        jobs = [{"model": "a", "state": "running"}, {"model": "b", "state": "queued"},
                {"model": "c", "state": "done"}, {"model": "d", "state": "failed"}]
        with patch.object(menu, "current_token", return_value="live"), \
                patch.object(menu, "request", return_value={"jobs": jobs}):
            self.assertTrue(menu.model_busy("a"))
            self.assertTrue(menu.model_busy("b"))
            self.assertFalse(menu.model_busy("c"))
            self.assertFalse(menu.model_busy("d"))
            jobs.append({"model": "e"})
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                menu.model_busy("e")

    def test_stop_refuses_to_interrupt_a_new_instance(self):
        with patch.object(menu, "current_token", side_effect=["old", "new"]), \
                patch.object(menu, "request", return_value={"jobs": []}) as request, \
                patch("builtins.input", return_value="y"):
            with self.assertRaisesRegex(RuntimeError, "服务实例已变化"):
                menu.stop()
            request.assert_called_once_with("/status")

    def test_install_is_confirmed_and_targeted_at_the_private_runtime(self):
        runtime = self.root / "private environment"
        with patch.object(menu, "current_token", return_value=None), patch.object(service, "RUNTIME", runtime), \
                patch.object(menu.shutil, "which", return_value="/bin/uv"), \
                patch("builtins.input", side_effect=["n", "y"]), patch.object(menu.subprocess, "run") as run:
            menu.install()
            run.assert_not_called()
            menu.install()
            self.assertEqual(run.call_count, 2)
            self.assertIn(str(runtime / "bin/python"), run.call_args.args[0])
            self.assertTrue(run.call_args.kwargs["check"])

    def test_menu_passes_reference_paths_and_seed_without_shell_splitting(self):
        ref = str(self.root / "我的照片 1.png")
        Path(ref).touch()
        data = {"model": "a", "prompt": "换衣", "width": 768, "height": 1024, "images": [ref], "seed": 0}
        with patch.object(menu, "request", side_effect=[
                {"models": [{"id": "a", "path": "/model", "label": "A"}]},
                {"id": "123", "output": "/out.png"}]) as request, \
                patch("builtins.input", side_effect=["1", "换衣", ref, "", "", "0"]):
            menu.submit()
            self.assertEqual(request.call_args.args, ("/jobs", data))

    def test_retry_reference_preserves_prompt_and_previous_files(self):
        first = self.root / "人像 1.JPG"
        second = self.root / "背景 2.webp"
        other = self.root / "note.txt"
        for path in (first, second, other):
            path.touch()
        answers = ["换背景", '"~/人像 1.JPG"', "relative.png", str(self.root / "missing.png"),
                   str(other), str(second).replace(" ", "\\ "), "", "", ""]
        with patch.dict(menu.os.environ, HOME=str(self.root)), \
                patch("builtins.input", side_effect=answers), \
                patch.object(menu, "request", return_value={"id": "123", "output": "/out.png"}) as request:
            menu.submit_job({"id": "a"})
        request.assert_called_once_with("/jobs", {"model": "a", "prompt": "换背景", "width": 768,
                                                 "height": 1024, "images": [str(first), str(second)]})
        for message in ("绝对路径", "找不到", "WebP"):
            self.assertIn(message, self.out.getvalue())

    def test_only_known_options_are_accepted_and_one_seed_is_used(self):
        model = {"id": "a", "command": "mflux-generate-flux2", "path": "/model", "base": "flux2-klein-9b"}
        data = {"model": "a", "prompt": "--output /unwanted", "seed": 0}
        with patch.object(service, "list_models", return_value=[model]), \
                patch.object(service, "executable", side_effect=lambda name: name):
            for extra in ({"output": "/unwanted"}, {"images": ["https://example.com/x.png"]},
                          {"images": ["missing.png"]}, {"seed": True}, {"width": 257}, {"height": 0},
                          {"prompt": " "}, {"seed": [1, 2]}, {"images": ["x"] * 5}):
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    service.validate_job(dict(data, **extra))
            args, seed = service.validate_job(data)
            self.assertEqual(seed, 0)
            self.assertEqual(args[args.index("--base-model") + 1], "flux2-klein-9b")
            self.assertIn("--low-ram", args)
            self.assertNotIn(data["prompt"], args)
            self.assertNotIn("-q", args)


if __name__ == "__main__":
    unittest.main()
