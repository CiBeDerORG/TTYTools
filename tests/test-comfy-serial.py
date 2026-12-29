"""Run both real supervisors on ephemeral ports with small stand-in engines."""
import json
import os
import runpy
import socket
import subprocess
import sys
import unittest
from pathlib import Path


MFLUX = runpy.run_path(str(Path(__file__).with_name("test-mflux-integration.py")))
COMFY = """
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

home = Path.home()
(home / "launched").touch()
args = sys.argv[1:]
assert args[args.index("--listen") + 1] == "0.0.0.0"
assert args[args.index("--port") + 1] == str(port)
assert "--disable-auto-launch" in args and "--cache-none" in args

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/queue":
            return self.send_error(404)
        busy = not (home / "finish-comfy").exists()
        body = json.dumps({"queue_running": [[1, "job"]] if busy else [], "queue_pending": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if busy:
            (home / "checked-busy").touch()

    def log_message(self, *_):
        pass

# Keep this test double local even though the real launch command enables LAN access.
with HTTPServer(("127.0.0.1", port), Handler) as server:
    (home / "comfy-pid").write_text(str(os.getpid()))
    server.timeout = 0.05
    while home.exists() and not (home / "crash-comfy").exists():
        server.handle_request()
    os._exit(17)
"""


@unittest.skipUnless(os.name == "posix", "The supervisors use POSIX locks")
class SerialTests(unittest.TestCase):
    # Reuse the isolated MFLUX fixture without collecting its tests a second time.
    fixture = MFLUX["ServiceTests"]
    request = fixture.request
    shutdown = fixture.shutdown
    submit = fixture.submit
    jobs = fixture.jobs
    wait_for = fixture.wait_for
    hold = fixture.hold

    def setUp(self):
        self.fixture.setUp(self)
        self.state = self.home / ".config/ttytools/comfyui/state.json"
        self.reservation = socket.socket()
        self.addCleanup(self.reservation.close)
        self.reservation.bind(("127.0.0.1", 0))
        self.comfy_port = self.reservation.getsockname()[1]
        root = self.home / ".local/share/ttytools/comfyui"
        (root / "venv/bin").mkdir(parents=True)
        (root / "venv/bin/python").symlink_to(sys.executable)
        (root / "ComfyUI").mkdir()
        (root / "ComfyUI/main.py").write_text(f"port = {self.comfy_port}\n" + COMFY)
        self.comfy_command = [sys.executable, "-c", f"import comfy_service as c; c.serve({self.comfy_port})"]

    def start_comfy(self):
        self.reservation.close()
        self.errors = self.home / "comfy-stderr"
        with self.errors.open("w") as errors:
            self.comfy = subprocess.Popen(self.comfy_command, cwd=MFLUX["LIB"], env=self.env, stderr=errors)
        self.addCleanup(self.stop_comfy)

    def stop_comfy(self):
        if self.comfy.poll() is None:
            self.comfy.terminate()
            try:
                self.comfy.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.comfy.kill()
                self.comfy.wait()

    def wait_state(self, state):
        def ready():
            if self.comfy.poll() is not None:
                self.fail(self.errors.read_text() or "ComfyUI supervisor exited unexpectedly")
            return self.state.exists() and json.loads(self.state.read_text())["state"] == state
        self.wait_for(ready)

    def test_comfy_waits_for_running_mflux(self):
        job = self.hold()
        self.start_comfy()
        self.wait_state("waiting")
        self.assertFalse((self.home / "launched").exists())
        (self.home / "release").touch()
        self.wait_state("running")
        self.assertEqual(self.jobs()[job]["state"], "done")

    def busy_comfy(self):
        self.start_comfy()
        self.wait_state("running")
        job = self.submit("after ComfyUI")
        self.wait_for(lambda: self.request("/status")["waiting_for"] == "ComfyUI")
        checked = self.home / "checked-busy"
        checked.unlink(missing_ok=True)
        self.wait_for(checked.exists)
        self.assertEqual(self.jobs()[job]["state"], "queued")
        self.assertFalse((self.home / "calls").exists())
        return job

    def test_mflux_resumes_after_comfy_drains(self):
        job = self.busy_comfy()
        pid = int((self.home / "comfy-pid").read_text())
        (self.home / "finish-comfy").touch()
        self.assertEqual(self.comfy.wait(timeout=10), 0, self.errors.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.wait_for(lambda: self.jobs()[job]["state"] == "done")

    def test_comfy_crash_releases_waiting_mflux(self):
        job = self.busy_comfy()
        (self.home / "crash-comfy").touch()
        self.assertNotEqual(self.comfy.wait(timeout=8), 0)
        self.wait_for(lambda: self.jobs()[job]["state"] == "done")

    def test_occupied_port_does_not_launch_comfy(self):
        self.reservation.listen()
        run = subprocess.run(self.comfy_command, cwd=MFLUX["LIB"], env=self.env, timeout=5, capture_output=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertFalse((self.home / "launched").exists())
        self.assertFalse(self.state.exists())
        self.assertTrue(self.reservation.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))


if __name__ == "__main__":
    unittest.main()
