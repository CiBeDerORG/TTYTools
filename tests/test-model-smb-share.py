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
        self.assertFalse(enabled)

    def test_smb_hash_status_detects_explicit_smb_nt(self):
        completed = __import__("subprocess").CompletedProcess(
            args=[], returncode=0, stdout="SMB-NT: on\n", stderr=""
        )
        with patch.object(smb, "PWPolicy", "/usr/bin/python3"), patch.object(smb, "run", return_value=completed):
            enabled, _ = smb.smb_hash_status("testuser")
        self.assertTrue(enabled)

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
