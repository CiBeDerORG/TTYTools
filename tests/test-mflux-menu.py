"""Offline checks for the model management entry, lifecycle and request validation."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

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
        data = {"model": "a", "prompt": "换衣", "width": 768, "height": 1024, "images": [ref], "seed": 0}
        with patch.object(menu, "request", side_effect=[
                {"models": [{"id": "a", "path": "/model", "label": "A"}]},
                {"id": "123", "output": "/out.png"}]) as request, \
                patch("builtins.input", side_effect=["1", "换衣", ref, "", "", "0"]):
            menu.submit()
            self.assertEqual(request.call_args.args, ("/jobs", data))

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
