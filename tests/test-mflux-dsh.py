"""Drive the DSH and management sockets separately with the existing fake MFLUX CLI."""
import http.client
import json
from pathlib import Path
import re
import runpy
import socket
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

FIXTURE = runpy.run_path(str(Path(__file__).with_name("test-mflux-integration.py")))
sys.path.insert(0, str(FIXTURE["LIB"]))
import mflux_dsh


class AddressTests(unittest.TestCase):
    def test_validates_only_the_mac_interface(self):
        mflux_dsh.validate_host("192.168.1.10")
        for value in ("0.0.0.0", "127.0.0.1", "1.2.3.4", "::", "172.32.0.1",
                      "localhost", None, 42, "192.168.1.11:8001"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                mflux_dsh.validate_host(value)

    def test_requires_an_http_safe_key(self):
        mflux_dsh.validate_key("custom-key_123+abc=")
        for key in ("", "-", "  ", "a b", "a\rb", "a\nb", "x" * 513, "\x00", "密钥", None):
            with self.subTest(key=key), self.assertRaises(ValueError):
                mflux_dsh.validate_key(key)

    def test_expired_links_do_not_disclose_files(self):
        provider = object.__new__(mflux_dsh.Provider)
        provider.links = {"expired": (1, {"state": "done", "output": "/old.png"})}
        with patch.object(mflux_dsh.time, "monotonic", return_value=2):
            self.assertIsNone(provider.execute(None, "result", "expired"))
        self.assertEqual(provider.links, {})

    def test_expired_wait_only_cancels_requests_that_have_not_started(self):
        provider = object.__new__(mflux_dsh.Provider)
        provider.pending = Mock()
        with patch.object(mflux_dsh, "Future") as future:
            task = future.return_value
            task.result.side_effect = [mflux_dsh.TimeoutError(), "already submitted"]
            task.cancel.return_value = False
            self.assertEqual(provider.call({}, "draw"), "already submitted")
            task.result.side_effect = mflux_dsh.TimeoutError()
            task.cancel.return_value = True
            with self.assertRaises(RuntimeError):
                provider.call({}, "draw")


class DshTests(unittest.TestCase):
    fixture = FIXTURE["ServiceTests"]
    request = fixture.request
    wait_for = fixture.wait_for
    shutdown = fixture.shutdown
    jobs = fixture.jobs
    # The test child allows *only* loopback and binds a second IP at the same port.
    service_setup = "s.mflux_dsh.PRIVATE = (s.mflux_dsh.IPv4Network('127.0.0.0/8'),); "
    interface = {"host": "127.0.0.2"}

    def setUp(self):
        with socket.socket() as sock:
            try:
                sock.bind((self.interface["host"], 0))
            except OSError:
                self.skipTest("Needs a second loopback address")
        self.fixture.setUp(self)
        self.config = self.token_file.with_name("dsh.json")
        self.assertIsNone(self.request("/status")["dsh"])
        self.assertEqual(self.request("/dsh"), {})
        self.key = "custom-key_123+abc="
        self.assertEqual(self.request("/dsh", dict(self.interface, key=self.key)), self.interface)
        self.assertNotEqual(self.key, self.token)

    def api(self, path, body=None, *, status=200, key=None, source="127.0.0.1"):
        conn = http.client.HTTPConnection(self.interface["host"], self.port, timeout=6, source_address=(source, 0))
        try:
            key = self.key if key is None else key
            headers = {"Host": "untrusted.example", "Content-Type": "application/json"}
            if key:
                headers["Authorization"] = "Bearer " + key
            conn.request("GET" if body is None else "POST", path,
                         None if body is None else json.dumps(body).encode(), headers)
            response = conn.getresponse()
            result = response.read()
            self.assertEqual(response.status, status, result)
            mime = response.headers.get_content_type()
            return json.loads(result) if mime == "application/json" else result
        finally:
            conn.close()

    def test_discovery_and_isolation(self):
        self.assertEqual(self.request("/status")["dsh"], self.interface)
        self.assertNotIn(self.key, json.dumps(self.request("/status")))
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.key, self.config.read_text())
        self.assertEqual(set(json.loads(self.config.read_text())), {"host", "salt", "verifier"})
        self.request("/stop", {}, status=401, token=self.key)
        self.request("/dsh", {"enabled": False}, status=401, token=self.key)
        for key in ("", "invalid", self.token):
            self.api("/models", key=key, status=401)
        for path in ("/jobs", "/stop", "/status", "/dsh"):
            self.api(path, {}, status=404)
            self.api(path, status=404)
        result = self.api("/models")
        self.assertEqual(result, self.api("/v1/models", source="127.0.0.3"))
        self.api("/v1/models", source="127.0.0.3", key="wrong", status=401)
        self.assertEqual(result["object"], "list")
        self.assertEqual({m["id"] for m in result["data"]}, {FIXTURE[m] for m in ("FLUX2", "FLUX3", "QWEN")})
        self.assertNotIn(str(self.home), json.dumps(result))
        self.assertNotIn("path", result["data"][0])
        self.assertEqual(len(self.request("/models")["models"]), 3)

    def test_streaming_submission_and_private_result_link(self):
        body = {"model": FIXTURE["FLUX3"], "stream": True, "tools": [],
                "messages": [{"role": "system", "content": "not the prompt"},
                             {"role": "user", "content": [{"type": "text", "text": "画图：hold"}]}]}
        wire = self.api("/v1/chat/completions", body).decode()
        self.assertTrue(wire.endswith("data: [DONE]\n\n"))
        data = json.loads(wire.split("\n\n")[1].removeprefix("data: "))
        text = data["choices"][0]["delta"]["content"]
        self.assertNotIn(self.key, text)
        self.assertNotIn(str(self.home), text)
        self.assertIn(f"http://127.0.0.2:{self.port}/results/", text)
        path = re.search(r"/results/[\w-]{43}", text)[0]
        self.wait_for(lambda: (self.home / "pid").exists())
        self.assertIn("自动显示图片", self.api(path, key="").decode())
        self.api("/results/" + "x" * 43, key="", status=404)
        (self.home / "release").touch()
        self.wait_for(lambda: next(iter(self.jobs().values()))["state"] == "done")
        self.assertEqual(self.api(path, key="", source="127.0.0.3"), FIXTURE["PNG"])
        command, args, prompt = json.loads((self.home / "calls").read_text())
        self.assertEqual((command, prompt), ("mflux-generate-flux3", "hold"))
        out = Path(args[args.index("--output") + 1])
        out.unlink()
        out.symlink_to(self.image)
        self.api(path, key="", status=404)

    def test_no_generation_for_auxiliary_messages_or_attachments(self):
        body = {"model": FIXTURE["FLUX3"], "messages": [{"role": "user", "content": "生成标题"}]}
        reply = self.api("/chat/completions", body)
        self.assertIn("画图", reply["choices"][0]["message"]["content"])
        body["messages"][0]["content"] = "画图：a cat"
        self.api("/chat/completions", dict(body, images=[str(self.image)]), status=400)
        self.api("/chat/completions", dict(body, model="missing"), status=400)
        self.api("/chat/completions", body, status=401, key="")
        self.assertFalse(self.jobs())
        self.assertIn("/results/", self.api("/chat/completions", body)["choices"][0]["message"]["content"])
        self.assertEqual(len(self.jobs()), 1)

    def test_key_rotation_invalidates_old_keys_and_image_links(self):
        body = {"model": FIXTURE["FLUX3"], "messages": [{"role": "user", "content": "画图：阳光"}]}
        reply = self.api("/chat/completions", body, source="127.0.0.3")
        path = re.search(r"/results/[\w-]{43}", reply["choices"][0]["message"]["content"])[0]
        self.request("/dsh", dict(self.interface, key="changed-key"))
        self.api(path, key="", status=404)
        self.api("/models", status=401)
        self.assertTrue(self.api("/models", key="changed-key")["data"])

    def test_persist_and_revoke(self):
        self.request("/dsh", self.interface, status=400)
        self.request("/dsh", dict(self.interface, key="-"), status=400)
        self.request("/stop", {})
        self.server.wait(timeout=5)
        self.server = subprocess.Popen(self.command, cwd=FIXTURE["LIB"], env=self.env)
        self.token = self.wait_for(lambda: self.token_file.exists() and self.token_file.read_text().strip())
        self.assertEqual(self.request("/dsh"), self.interface)
        self.assertTrue(self.api("/models")["data"])
        self.assertEqual(self.request("/dsh", {"enabled": False}), {})
        self.assertFalse(self.config.exists())
        with self.assertRaises(ConnectionError):
            self.api("/models")
        with socket.socket() as busy:
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            busy.bind((self.interface["host"], self.port))
            busy.listen()
            self.request("/dsh", dict(self.interface, key="occupied"), status=503)
            self.assertFalse(self.config.exists())
            self.assertIsNone(self.request("/status")["dsh"])
        self.assertEqual(self.request("/dsh", dict(self.interface, key="new-key")), self.interface)
        self.api("/models", status=401)

    def test_unsafe_saved_settings_keep_the_native_service_available(self):
        self.request("/stop", {})
        self.server.wait(timeout=5)
        self.config.chmod(0o644)
        self.server = subprocess.Popen(self.command, cwd=FIXTURE["LIB"], env=self.env)
        self.token = self.wait_for(lambda: self.token_file.exists() and self.token_file.read_text().strip())
        status = self.request("/status")
        self.assertIsNone(status["dsh"])
        self.assertTrue(status["dsh_error"])
        self.assertTrue(self.request("/models")["models"])
        with self.assertRaises(ConnectionError):
            self.api("/models")
        self.request("/dsh", {"enabled": False})
        self.assertFalse(self.config.exists())


if __name__ == "__main__":
    unittest.main()
