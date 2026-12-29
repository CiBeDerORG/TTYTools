"""Exercise the loopback API and worker processes without MLX or real models."""
import base64
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


LIB = Path(__file__).resolve().parents[1] / "lib"
FLUX2 = "flux2-klein-9b-mflux-q8"
FLUX3 = "flux-3-image-klein-mflux-q8"
QWEN = "qwen-image-2-1-turbo-mflux-q8"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
FAKE = r"""
import json, os, sys, time
from pathlib import Path

home = Path.home()
args = sys.argv[1:]
assert args[args.index("--prompt") + 1] == "-"
prompt = sys.stdin.read().rstrip("\n")
with (home / "calls").open("a") as log:
    print(json.dumps([Path(sys.argv[0]).name, args, prompt]), file=log)
if prompt == "hold":
    (home / "pid").write_text(str(os.getpid()))
    deadline = time.monotonic() + 15
    while not (home / "release").exists():
        if time.monotonic() > deadline:
            sys.exit(2)
        time.sleep(0.02)
if prompt == "fail":
    sys.exit(1)
Path(args[args.index("--output") + 1]).write_bytes((home / "sample image.png").read_bytes())
"""


@unittest.skipUnless(os.name == "posix", "MFLUX requires POSIX executables")
class ServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mflux test ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.image = self.home / "sample image.png"
        self.image.write_bytes(PNG)
        self.token_file = self.home / ".config/ttytools/mflux/token"
        for name in (FLUX2, FLUX3, QWEN):
            root = self.home / "AI/models/mflux-community" / name / "IMAGE-Q8"
            for role in ("transformer", "text_encoder", "vae", "tokenizer"):
                folder = root / role
                folder.mkdir(parents=True)
                if role == "tokenizer":
                    (folder / "tokenizer.json").write_text("{}")
                else:
                    (folder / "0.safetensors").write_bytes(b"weights")
                    (folder / "model.safetensors.index.json").write_text('{"weight_map":{"x":"0.safetensors"}}')
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (bin_dir / "python3").symlink_to(sys.executable)
        for model in ("flux2", "flux3", "qwen-2.1"):
            for suffix in ("", "-edit"):
                path = bin_dir / f"mflux-generate-{model}{suffix}"
                path.write_text("#!/usr/bin/env python3\n" + FAKE)
                path.chmod(0o700)
        self.env = {"HOME": str(self.home), "PATH": str(bin_dir), "PYTHONUTF8": "1",
                    "PYTHONDONTWRITEBYTECODE": "1"}
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        setup = getattr(self, "service_setup", "")
        self.command = [sys.executable, "-c", f"import mflux_service as s; {setup}s.serve({self.port})"]
        self.server = subprocess.Popen(self.command, cwd=LIB, env=self.env)
        self.addCleanup(self.shutdown)
        self.token = self.wait_for(lambda: self.token_file.exists() and self.token_file.read_text().strip())
        self.assertEqual(self.request("/status")["pid"], self.server.pid)

    def shutdown(self):
        (self.home / "release").touch()
        if self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait()

    def request(self, path, data=None, status=200, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + (token or self.token)}
            body = None if data is None else json.dumps(data).encode()
            conn.request("GET" if body is None else "POST", path, body, headers)
            response = conn.getresponse()
            content = response.read()
            self.assertEqual(response.status, status, content)
            return json.loads(content) if content else None
        finally:
            conn.close()

    def wait_for(self, check):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.assertIsNone(self.server.poll(), "MFLUX server exited unexpectedly")
            value = check()
            if value:
                return value
            time.sleep(0.03)
        self.fail("Timed out waiting for server or worker")

    def submit(self, prompt, model=FLUX2, images=()):
        return self.request("/jobs", {"model": model, "prompt": prompt, "images": images}, 202)["id"]

    def jobs(self):
        return {job["id"]: job for job in self.request("/status")["jobs"]}

    def hold(self):
        job = self.submit("hold")
        pid = self.home / "pid"
        self.wait_for(lambda: pid.exists() and pid.read_text())
        return job

    def test_publish_external_model_and_protect_queued_job_until_done(self):
        relative = Path("mflux-community") / FLUX3 / "IMAGE-Q8"
        local = self.home / "AI/models" / relative
        repo = self.home / "external models"
        external = repo / relative
        external.parent.mkdir(parents=True)
        local.rename(external)
        # FLUX 3 packages the tokenizer alongside the text encoder weights.
        (external / "tokenizer/tokenizer.json").rename(external / "text_encoder/tokenizer.json")
        (external / "tokenizer").rmdir()
        (self.home / ".config/ttytools/model-repository.path").write_text(str(repo))
        self.hold()  # Keep the next model queued, with no CLI process using its path.

        def menu(answers):
            script = (f"import mflux_service as s; s.PORT = {self.port}\n"
                      "import model_repository as repo\n"
                      "repo.repository_module().publishing_menu(None)")
            result = subprocess.run([sys.executable, "-c", script], cwd=LIB, env=self.env,
                                    input=answers, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        # Two local models precede the external model. Only the latter has a backup.
        # A directory entered by mistake can be corrected to text-to-image in place.
        folder = self.home / "image"
        folder.mkdir()
        output = menu(f"2\n3\ny\nnew picture\n{folder}\n\n\n42\n\n3\n1\n\n0\n")
        self.assertIn("文件夹", output)
        self.assertIn("文生图", output)
        self.assertIn(str(self.home / "AI/outputs/mflux"), output)
        self.assertIn("视觉模型已发布", output)
        self.assertIn("FLUX 3 Image Klein · Q8", output)
        self.assertIn("有任务排队", output)
        self.assertTrue(local.is_dir())
        job, = [job for job in self.jobs().values() if job["model"] == FLUX3]
        self.assertEqual((job["state"], job["seed"]), ("queued", 42))
        (self.home / "release").touch()
        self.wait_for(lambda: self.jobs()[job["id"]]["state"] == "done")
        command, args, prompt = json.loads((self.home / "calls").read_text().splitlines()[-1])
        self.assertEqual((command, prompt), ("mflux-generate-flux3", "new picture"))
        self.assertEqual(args[args.index("--base-model") + 1], "flux3-image-klein")
        self.assertIn("--low-ram", args)
        self.assertEqual(args[args.index("--model") + 1], str(local))
        self.assertIn("已卸载", menu("3\n1\ny\n\n0\n"))
        self.assertFalse(local.exists())
        self.assertTrue(external.is_dir())
        self.assertEqual(self.request("/status")["pid"], self.server.pid)

    def test_serial_edit_and_recovery_after_failure(self):
        models = self.request("/models")["models"]
        self.assertEqual({model["id"] for model in models}, {FLUX2, FLUX3, QWEN})
        first = self.hold()
        failed = self.submit("fail", QWEN)
        prompt = '换一件 "blue jacket" & keep the pose'
        edited = self.submit(prompt, FLUX3, [str(self.image)])
        jobs = self.jobs()
        self.assertEqual([jobs[key]["state"] for key in (first, failed, edited)], ["running", "queued", "queued"])
        (self.home / "release").touch()
        self.wait_for(lambda: self.jobs()[edited]["state"] in ("done", "failed"))
        jobs = self.jobs()
        self.assertEqual(jobs[failed]["state"], "failed")
        self.assertNotEqual(jobs[first]["output"], jobs[edited]["output"])
        for key in (first, edited):
            self.assertEqual(jobs[key]["state"], "done", jobs[key])
            self.assertEqual(Path(jobs[key]["output"]).read_bytes(), PNG)
        calls = [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]
        self.assertEqual([call[0] for call in calls], ["mflux-generate-flux2", "mflux-generate-qwen-2.1",
                                                       "mflux-generate-flux3-edit"])
        self.assertEqual(calls[-1][2], prompt)
        self.assertIn(str(self.image), calls[-1][1])

    def test_port_conflict_preserves_authentication(self):
        self.assertEqual(self.token_file.stat().st_mode & 0o777, 0o600)
        self.request("/status", status=401, token="wrong")
        self.request("/stop", {}, status=401, token="wrong")
        subprocess.run(self.command, cwd=LIB, env=self.env, timeout=5, capture_output=True)
        self.assertEqual(self.token_file.read_text().strip(), self.token)
        self.assertEqual(self.request("/status")["pid"], self.server.pid)

    def test_removed_reference_fails_only_its_job_and_queue_is_bounded(self):
        self.hold()
        ref = self.home / "temporary reference.png"
        ref.write_bytes(PNG)
        missing = self.submit("edit", images=[str(ref)])
        ref.unlink()
        for i in range(7):
            self.submit(f"next {i}")
        self.request("/jobs", {"model": FLUX2, "prompt": "extra"}, status=429)
        (self.home / "release").touch()
        self.wait_for(lambda: self.jobs()[missing]["state"] == "failed")
        self.assertNotIn("mflux-generate-flux2-edit", (self.home / "calls").read_text())

    def test_stop_terminates_active_worker(self):
        self.hold()
        pid = int((self.home / "pid").read_text())
        self.request("/stop", {})
        self.server.wait(timeout=8)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
