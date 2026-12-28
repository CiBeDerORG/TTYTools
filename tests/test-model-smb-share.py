#!/usr/bin/env python3
import importlib.util
import json
import tempfile
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "lib" / "model-smb-share.py"
sys.path.insert(0, str(MODULE_PATH.parent))
SPEC = importlib.util.spec_from_file_location("model_smb_share", MODULE_PATH)
smb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smb)


class ModelSmbShareTests(unittest.TestCase):
    def test_share_name_validation(self):
        self.assertTrue(smb.validate_share_name("AI模型"))
        self.assertTrue(smb.validate_share_name("Qwen4-35B-A3B"))
        self.assertFalse(smb.validate_share_name(""))
        self.assertFalse(smb.validate_share_name("../models"))
        self.assertFalse(smb.validate_share_name("models\\share"))
        self.assertFalse(smb.validate_share_name("models:share"))
        self.assertFalse(smb.validate_share_name("x" * 81))
        self.assertFalse(smb.validate_share_name("bad\nname"))

    def test_config_is_saved_without_credentials_and_private_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            config_path = Path(temporary) / "model-smb-share.json"
            data = {
                "path": "/Volumes/Models",
                "record_name": "TTYTools-ModelRepository",
                "share_name": "AI模型",
                "read_only": True,
                "managed_by": "TTYTools",
            }
            with patch.object(smb, "SMB_CONFIG", config_path):
                smb.save_config(data)
                loaded = smb.load_config()
            self.assertEqual(loaded, data)
            self.assertNotIn("password", config_path.read_text(encoding="utf-8").lower())
            self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)

    def test_current_user_name_rejects_shell_metacharacters(self):
        with patch.dict("os.environ", {"SUDO_USER": "valid-user"}):
            self.assertEqual(smb.current_user(), "valid-user")
        with patch.dict("os.environ", {"SUDO_USER": "bad;user"}):
            with self.assertRaises(ValueError):
                smb.current_user()

    def test_smb_hash_status_does_not_assume_enabled_without_explicit_value(self):
        completed = __import__("subprocess").CompletedProcess(
            args=[], returncode=0, stdout="Hash types: CRAM-MD5 SHA1\n", stderr=""
        )
        with patch.object(smb, "PWPolicy", "/usr/bin/python3"), patch.object(smb, "run", return_value=completed):
            enabled, _ = smb.smb_hash_status("testuser")
            self.assertIs(enabled, False)
            completed.stdout = ""
            self.assertIsNone(smb.smb_hash_status("testuser")[0])

    def test_smb_hash_status_detects_explicit_smb_nt(self):
        completed = __import__("subprocess").CompletedProcess(
            args=[], returncode=0, stdout="SMB-NT: on\n", stderr=""
        )
        with patch.object(smb, "PWPolicy", "/usr/bin/python3"), patch.object(smb, "run", return_value=completed):
            enabled, _ = smb.smb_hash_status("testuser")
        self.assertTrue(enabled)

    def test_failed_auth_only_rolls_back_a_previously_disabled_hash(self):
        with patch("builtins.input", return_value="y"), patch.object(smb, "current_user", return_value="user"), \
                patch.object(smb, "sudo_ready", return_value=True), patch.object(smb, "sudo_run") as sudo, \
                patch.object(smb, "smb_hash_status") as status, patch.object(smb.pty, "spawn") as spawn, \
                patch("builtins.print"):
            sudo.return_value.returncode = 0
            for before in (True, None, False):
                for exit_status in (256, 0):
                    with self.subTest(before=before, exit_status=exit_status):
                        sudo.reset_mock()
                        spawn.return_value = exit_status
                        status.side_effect = [(before, ""), (None, "unknown")]
                        self.assertFalse(smb.initialize_smb_user_auth())
                        changes = [call.args[0][-1] for call in sudo.call_args_list]
                        self.assertEqual(changes, ["on", "off"] if before is False else ["on"])

    def test_share_edits_require_current_repository_and_existing_record(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(smb.common, "repository_module") as module, \
                patch.object(smb, "load_config") as config, patch.object(smb, "save_config"), \
                patch.object(smb, "sudo_ready", return_value=True), patch.object(smb, "sudo_run") as sudo, \
                patch.object(smb, "list_share_records") as records, patch.object(smb, "repository_path"), \
                patch.object(smb, "smb_hash_status", return_value=(True, "")), patch("builtins.print"):
            root = Path(tmp).resolve()
            other = root / "other"
            other.mkdir()
            config.return_value = {"path": str(root), "record_name": "Models", "share_name": "Models"}
            sudo.return_value.returncode = 0
            listing = f"name: Models\npath: {root}\n"
            for choice, value in (("3", "NewName"), ("4", "2")):
                for current, raw in ((other, listing), (root, ""), (root, listing)):
                    with self.subTest(choice=choice, current=current, raw=raw):
                        module.return_value.active_repository.return_value = current
                        records.return_value = ([], raw)
                        sudo.reset_mock()
                        with patch("builtins.input", side_effect=[choice, value, "0"]):
                            smb.smb_menu()
                        if current == root and raw:
                            self.assertEqual(sudo.call_args.args[0][:3], [smb.SHARING, "-e", "Models"])
                        else:
                            sudo.assert_not_called()

    def test_share_text_parser_matches_name_and_exact_path_across_multiple_records(self):
        listing = """name: OtherShare\npath: /Volumes/Other\nsmb: {\n}\n\nname: TTYTools-ModelRepository\npath: /Volumes/Models\nsmb: {\n}\n"""
        self.assertTrue(smb.share_text_has_record(listing, "TTYTools-ModelRepository", "/Volumes/Models"))
        self.assertFalse(smb.share_text_has_record(listing, "TTYTools-ModelRepository", "/Volumes/Other"))
        self.assertFalse(smb.share_text_has_record(listing, "OtherShare", "/Volumes/Models"))

    def test_share_configuration_never_contains_password_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            config_path = Path(temporary) / "share.json"
            with patch.object(smb, "SMB_CONFIG", config_path):
                smb.save_config({"path": "/Volumes/Models", "share_name": "Models"})
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertFalse(any("password" in key.casefold() for key in saved))


if __name__ == "__main__":
    unittest.main(verbosity=2)
