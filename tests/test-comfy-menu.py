"""Menu routing and lifecycle safeguards for the headless ComfyUI service."""
from contextlib import ExitStack, redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import comfy_menu as menu
import comfy_service as service
import image_engine
import mflux_menu
import model_repository


class ComfyMenuTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.out = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.multiple(service, ROOT=root, CONTROL=root / "supervisor.lock",
                                          SUBMISSION=root / "submit.lock", STATE=root / "state.json",
                                          STOP=root / "stop"))
        stack.enter_context(patch.multiple(image_engine, SLOT=root / "gpu",
                                          MFLUX_CAPABLE=root / "capable", MFLUX_WAITING=root / "waiting"))
        self.state = {"state": "running", "instance": "ours", "pid": 13}

    def test_model_menu_routes_to_headless_service(self):
        publish = model_repository.repository_module()
        with patch.object(sys, "platform", "darwin"), patch.object(sys, "argv", ["model-publish.py"]), \
                patch("builtins.input", side_effect=["6", "1", "3", "0", "0"]), \
                patch.object(menu, "start") as start, patch.object(menu, "status") as status:
            self.assertEqual(publish.main(), 0)
        start.assert_called_once()
        status.assert_called_once()
        self.assertIn("6. ComfyUI 服务管理", self.out.getvalue())
        self.assertIn("127.0.0.1:8188", self.out.getvalue())

    def test_stale_state_and_unrelated_listener_are_never_controlled(self):
        service.write_record(service.STATE, '{"state":"running","instance":"stale","pid":13}')
        with patch.object(service, "port_in_use", return_value=True), \
                patch.object(menu.subprocess, "Popen") as popen:
            self.assertIsNone(service.current())
            with self.assertRaisesRegex(RuntimeError, "占用"):
                menu.start()
            self.assertTrue(menu.stop())
            self.assertFalse(service.STOP.exists())
            popen.assert_not_called()

    def test_old_mflux_cannot_run_with_comfy(self):
        with patch.object(mflux_menu, "current_token", return_value="legacy"):
            with self.assertRaisesRegex(RuntimeError, "重启 MFLUX"):
                service.check_mflux()
            with image_engine.exclusive(image_engine.MFLUX_CAPABLE):
                service.check_mflux()

    def test_restart_requires_confirmation_and_matching_instance(self):
        with patch.object(service, "current", return_value=self.state), patch.object(menu, "start") as start, \
                patch("builtins.input", return_value="n"):
            menu.restart()
            start.assert_not_called()
        with patch.object(service, "current", side_effect=[self.state, dict(self.state, instance="other")]), \
                patch("builtins.input", return_value="y"), self.assertRaisesRegex(RuntimeError, "已变化"):
            menu.stop()
        self.assertFalse(service.STOP.exists())

    def test_stop_is_scoped_to_the_supervisor_and_does_not_signal_pid(self):
        with patch.object(service, "current", return_value=self.state), patch("builtins.input", return_value="y"), \
                patch("os.kill") as kill:
            self.assertTrue(menu.stop())
            self.assertEqual(service.STOP.read_text(), "ours")
            kill.assert_not_called()

    def test_submit_refuses_handover_or_replaced_instance(self):
        with patch.object(menu.workflow, "submit", side_effect=lambda send: send(b"{}")), \
                patch.object(menu.workflow, "post_prompt") as post:
            with patch.object(service, "current", return_value=self.state), \
                    image_engine.exclusive(image_engine.MFLUX_WAITING), self.assertRaisesRegex(RuntimeError, "切换"):
                menu.submit()
            with patch.object(service, "current", side_effect=[self.state, dict(self.state, instance="new")]), \
                    self.assertRaisesRegex(RuntimeError, "实例已变化"):
                menu.submit()
            post.assert_not_called()
            with patch.object(service, "current", return_value=self.state):
                menu.submit()
            post.assert_called_once_with(b"{}")

    def test_install_and_active_controller_exclude_each_other(self):
        with image_engine.exclusive(service.CONTROL), patch.object(menu.runtime, "install") as install:
            with self.assertRaisesRegex(RuntimeError, "停止 ComfyUI"):
                menu.install()
            install.assert_not_called()


if __name__ == "__main__":
    unittest.main()
