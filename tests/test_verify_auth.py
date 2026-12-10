"""Tests for scripts/verify_auth.py — URL calculation and secret redaction"""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

# Load scripts/verify_auth.py as a module (scripts/ is not a package)
_SPEC = importlib.util.spec_from_file_location(
    "verify_auth", Path(__file__).parent.parent / "scripts" / "verify_auth.py"
)
verify_auth = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify_auth)


class TestCalculateMcpUrl:
    def test_hash_matches_server_derivation_with_salt(self):
        result = verify_auth.calculate_mcp_url(
            "my-test-key", "example.com", True, "pepper"
        )
        expected = hashlib.sha256(b"peppermy-test-key").hexdigest()
        assert result["api_key_hash"] == expected
        assert (
            result["endpoints"]["mcp"]
            == f"https://example.com/app/my-test-key/{expected}/mcp"
        )

    def test_hash_without_salt(self):
        result = verify_auth.calculate_mcp_url("my-test-key", "example.com", True, "")
        assert result["api_key_hash"] == hashlib.sha256(b"my-test-key").hexdigest()
        assert result["md5_salt_used"] is False


class TestRedaction:
    def test_mask_keeps_ends_only(self):
        assert verify_auth._mask("abcdefghijkl") == "abcd...ijkl"

    def test_mask_short_values_fully_hidden(self):
        assert verify_auth._mask("short") == "*****"

    def test_redact_result_masks_key_hash_and_urls(self):
        result = verify_auth.calculate_mcp_url(
            "supersecretapikey123", "example.com", True, "s"
        )
        redacted = verify_auth.redact_result(result)
        assert "supersecretapikey123" not in json.dumps(redacted)
        assert result["api_key_hash"] not in json.dumps(redacted)
        # Health endpoint has no secrets and must survive untouched
        assert redacted["endpoints"]["health"] == result["endpoints"]["health"]

    def test_redact_result_does_not_mutate_input(self):
        result = verify_auth.calculate_mcp_url(
            "supersecretapikey123", "example.com", True, "s"
        )
        verify_auth.redact_result(result)
        assert result["api_key"] == "supersecretapikey123"


class TestMainOutput:
    def _run_main(self, argv, capsys, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["verify_auth.py", *argv])
        monkeypatch.delenv("MCP_API_KEY", raising=False)
        monkeypatch.delenv("MD5_SALT", raising=False)
        verify_auth.main()
        return capsys.readouterr().out

    def test_default_output_is_redacted(self, capsys, monkeypatch):
        out = self._run_main(["--api-key", "supersecretapikey123"], capsys, monkeypatch)
        assert "supersecretapikey123" not in out
        assert "--show-secrets" in out  # hint for revealing

    def test_show_secrets_reveals_full_url(self, capsys, monkeypatch):
        out = self._run_main(
            ["--api-key", "supersecretapikey123", "--show-secrets"], capsys, monkeypatch
        )
        assert "supersecretapikey123" in out

    def test_json_output_redacted_by_default(self, capsys, monkeypatch):
        out = self._run_main(
            ["--api-key", "supersecretapikey123", "--json"], capsys, monkeypatch
        )
        assert "supersecretapikey123" not in out
        json.loads(out)  # must still be valid JSON

    def test_json_show_secrets(self, capsys, monkeypatch):
        out = self._run_main(
            ["--api-key", "supersecretapikey123", "--json", "--show-secrets"],
            capsys,
            monkeypatch,
        )
        data = json.loads(out)
        assert data["api_key"] == "supersecretapikey123"

    @pytest.mark.parametrize(
        ("key_from_env", "salt_from_env"),
        [(True, True), (True, False), (False, True), (False, False)],
        ids=["env-env", "env-arg", "arg-env", "arg-arg"],
    )
    def test_key_and_salt_from_env_or_args(
        self, capsys, monkeypatch, key_from_env, salt_from_env
    ):
        argv = ["verify_auth.py", "--json", "--show-secrets"]
        monkeypatch.delenv("MCP_API_KEY", raising=False)
        monkeypatch.delenv("MD5_SALT", raising=False)
        if key_from_env:
            monkeypatch.setenv("MCP_API_KEY", "supersecretapikey123")
        else:
            argv += ["--api-key", "supersecretapikey123"]
        if salt_from_env:
            monkeypatch.setenv("MD5_SALT", "pepper")
        else:
            argv += ["--md5-salt", "pepper"]
        monkeypatch.setattr(sys, "argv", argv)
        verify_auth.main()
        data = json.loads(capsys.readouterr().out)
        assert (
            data["api_key_hash"]
            == hashlib.sha256(b"peppersupersecretapikey123").hexdigest()
        )

    def test_missing_key_exits_nonzero(self, capsys, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["verify_auth.py"])
        monkeypatch.delenv("MCP_API_KEY", raising=False)
        with pytest.raises(SystemExit) as exc:
            verify_auth.main()
        assert exc.value.code == 1


GET_MCP_URL = Path(__file__).parent.parent / "scripts" / "get_mcp_url.sh"


def _run_get_mcp_url(tmp_path, args, **env):
    return subprocess.run(
        ["sh", str(GET_MCP_URL), *args],
        check=False,
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", ""), **env},
        capture_output=True,
        text=True,
        timeout=30,
    )


class TestGetMcpUrlScript:
    @pytest.mark.parametrize(
        ("salt", "args", "base"),
        [
            ("pepper", ["example.com"], "https://example.com"),
            ("", ["example.com"], "https://example.com"),
            ("pepper", ["--no-https", "localhost:8080"], "http://localhost:8080"),
        ],
        ids=["salted", "unsalted", "http"],
    )
    def test_prints_only_the_server_url(self, tmp_path, salt, args, base):
        key = "supersecretapikey123"
        result = _run_get_mcp_url(tmp_path, args, MCP_API_KEY=key, MD5_SALT=salt)
        assert result.returncode == 0, result.stderr
        expected_hash = hashlib.sha256(f"{salt}{key}".encode()).hexdigest()
        assert result.stdout == f"{base}/app/{key}/{expected_hash}/mcp\n"
        assert f"{base}/app/health" in result.stderr
        # The key appears only inside the URL, never on its own line or in stderr.
        assert key not in result.stderr

    @pytest.mark.parametrize(
        ("args", "env"),
        [
            (["example.com"], {}),
            (["supersecretapikey123", "example.com"], {}),
        ],
        ids=["no-key-in-env", "key-as-argument"],
    )
    def test_refuses_without_key_in_env(self, tmp_path, args, env):
        result = _run_get_mcp_url(tmp_path, args, **env)
        assert result.returncode != 0
        assert result.stdout == ""
        assert "MCP_API_KEY" in result.stderr
        assert "supersecretapikey123" not in result.stderr
