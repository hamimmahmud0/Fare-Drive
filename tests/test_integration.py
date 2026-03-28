from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def run_cli(*args: str, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        [PYTHON, "-m", "fare_drive.cli", *args],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and completed.returncode != 0:
        raise AssertionError(f"Command failed: {' '.join(args)}\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}")
    return completed


def wait_for_port(host: str, port: int, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.5)
            try:
                sock.connect((host, port))
            except OSError:
                time.sleep(0.1)
                continue
            return
    raise AssertionError(f"Timed out waiting for {host}:{port}")


class FareDriveIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.server_root = self.root / "server"
        self.local_config = self.root / "client-config"
        self.downloads = self.root / "downloads"
        self.sync_dir = self.root / "sync"
        self.samples = self.root / "samples"
        self.samples.mkdir()
        (self.samples / "hello.txt").write_text("hello world\n", encoding="utf-8")
        nested = self.samples / "dir" / "nested"
        nested.mkdir(parents=True)
        (nested / "note.txt").write_text("nested data\n", encoding="utf-8")
        self.port = self._find_port()
        self.endpoint = f"http://127.0.0.1:{self.port}"
        self.env = os.environ | {"HOME": str(self.local_config), "PYTHONPATH": str(REPO_ROOT / "src")}
        run_cli(
            "server",
            "init",
            "--root",
            str(self.server_root),
            "--username",
            "demo",
            "--password",
            "demo-pass",
            "--storage-limit-gb",
            "0.001",
            env=self.env,
        )
        self.server_process = subprocess.Popen(
            [
                PYTHON,
                "-m",
                "fare_drive.cli",
                "server",
                "run",
                "--root",
                str(self.server_root),
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--public-url",
                self.endpoint,
            ],
            cwd=REPO_ROOT,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        wait_for_port("127.0.0.1", self.port)

    def tearDown(self) -> None:
        if hasattr(self, "server_process"):
            self.server_process.send_signal(signal.SIGINT)
            try:
                self.server_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server_process.kill()
            if self.server_process.stdout is not None:
                self.server_process.stdout.close()
            if self.server_process.stderr is not None:
                self.server_process.stderr.close()
        self.tempdir.cleanup()

    def test_end_to_end_features(self) -> None:
        login = run_cli(
            "client",
            "login",
            "--endpoint",
            self.endpoint,
            "--username",
            "demo",
            "--password",
            "demo-pass",
            env=self.env,
        )
        self.assertIn("Logged in", login.stdout)

        status = run_cli("client", "status", env=self.env)
        status_payload = json.loads(status.stdout)
        self.assertEqual(status_payload["drive_status"], "online")

        server_status = run_cli("server", "status", "--root", str(self.server_root), env=self.env)
        self.assertIn('"storage_limit_bytes"', server_status.stdout)
        self.assertIn('"trash_used_bytes"', server_status.stdout)

        put_file = run_cli(
            "client",
            "put",
            str(self.samples / "hello.txt"),
            "--remote-path",
            "docs/hello.txt",
            env=self.env,
        )
        self.assertIn("Uploaded", put_file.stdout)

        put_dir = run_cli(
            "client",
            "put",
            str(self.samples / "dir"),
            "--remote-path",
            "archives/demo",
            env=self.env,
        )
        self.assertIn("Uploaded", put_dir.stdout)

        get_file = run_cli(
            "client",
            "get",
            "docs/hello.txt",
            "--output",
            str(self.downloads),
            env=self.env,
        )
        self.assertIn("Downloaded", get_file.stdout)
        self.assertEqual((self.downloads / "hello.txt").read_text(encoding="utf-8"), "hello world\n")

        get_dir = run_cli(
            "client",
            "get",
            "archives/demo",
            "--output",
            str(self.downloads),
            env=self.env,
        )
        self.assertIn("Downloaded", get_dir.stdout)
        self.assertEqual(
            (self.downloads / "demo" / "nested" / "note.txt").read_text(encoding="utf-8"),
            "nested data\n",
        )

        sync_list = run_cli("client", "sync", env=self.env)
        sync_payload = json.loads(sync_list.stdout)
        listed = {entry["path"] for entry in sync_payload["entries"]}
        self.assertIn("docs/hello.txt", listed)
        self.assertIn("archives/demo/nested/note.txt", listed)

        stale = self.sync_dir / "stale.txt"
        self.sync_dir.mkdir(parents=True, exist_ok=True)
        stale.write_text("old\n", encoding="utf-8")
        sync_pull = run_cli("client", "sync", "--output", str(self.sync_dir), env=self.env)
        self.assertIn("Synchronized", sync_pull.stdout)
        self.assertFalse(stale.exists())
        self.assertEqual((self.sync_dir / "docs" / "hello.txt").read_text(encoding="utf-8"), "hello world\n")

        share = run_cli("client", "share", "docs/hello.txt", "--expires-in", "300", env=self.env)
        share_payload = json.loads(share.stdout)
        with urllib.request.urlopen(share_payload["share_url"]) as response:
            self.assertEqual(response.read().decode("utf-8"), "hello world\n")

        access_token = run_cli(
            "server",
            "issue-access-token",
            "--root",
            str(self.server_root),
            "--endpoint",
            self.endpoint,
            "--expires-in",
            "300",
            env=self.env,
        ).stdout.strip()
        login_token = run_cli("client", "login-token", "--access-token", access_token, env=self.env)
        self.assertIn("Stored token login", login_token.stdout)
        token_status = run_cli("client", "status", env=self.env)
        self.assertEqual(json.loads(token_status.stdout)["drive_status"], "online")

        delete = run_cli("client", "delete", "docs/hello.txt", env=self.env)
        self.assertIn("Moved docs/hello.txt to trash", delete.stdout)
        trash_files = sorted((self.server_root / "trash").glob("*_hello.txt"))
        self.assertTrue(trash_files)

        sync_after_delete = json.loads(run_cli("client", "sync", env=self.env).stdout)
        remaining = {entry["path"] for entry in sync_after_delete["entries"]}
        self.assertNotIn("docs/hello.txt", remaining)

    def test_storage_limit_and_tunnel_hook(self) -> None:
        run_cli(
            "client",
            "login",
            "--endpoint",
            self.endpoint,
            "--username",
            "demo",
            "--password",
            "demo-pass",
            env=self.env,
        )

        large_file = self.root / "large.bin"
        large_file.write_bytes(b"x" * (2 * 1024 * 1024))
        limit_test = run_cli(
            "client",
            "put",
            str(large_file),
            "--remote-path",
            "limits/large.bin",
            env=self.env,
            check=False,
        )
        self.assertNotEqual(limit_test.returncode, 0)
        self.assertIn("Storage limit exceeded", limit_test.stderr)

        fake_cloudflared = self.root / "fake-cloudflared.sh"
        fake_cloudflared.write_text(
            "#!/usr/bin/env bash\n"
            "echo 'Quick Tunnel created at https://example.trycloudflare.com'\n"
            "sleep 30\n",
            encoding="utf-8",
        )
        fake_cloudflared.chmod(0o755)
        env_file = REPO_ROOT / ".env"
        original_env = env_file.read_text(encoding="utf-8") if env_file.exists() else None
        try:
            env_file.write_text("", encoding="utf-8")
            tunnel = run_cli(
                "server",
                "start-tunnel",
                "--root",
                str(self.server_root),
                "--local-url",
                self.endpoint,
                "--cloudflared-bin",
                str(fake_cloudflared),
                env=self.env,
            )
            self.assertIn("Started cloudflared", tunnel.stdout)
            state = json.loads((self.server_root / ".fare-drive" / "runtime.json").read_text(encoding="utf-8"))
            self.assertEqual(state["public_url"], "https://example.trycloudflare.com")
            self.assertIsInstance(state["cloudflared_pid"], int)
            os.kill(state["cloudflared_pid"], signal.SIGTERM)
        finally:
            if original_env is None:
                env_file.unlink(missing_ok=True)
            else:
                env_file.write_text(original_env, encoding="utf-8")

    def test_run_starts_tunnel_automatically(self) -> None:
        env_file = REPO_ROOT / ".env"
        original_env = env_file.read_text(encoding="utf-8") if env_file.exists() else None
        fake_cloudflared = self.root / "run-fake-cloudflared.sh"
        auto_root = self.root / "auto-run-server"
        fake_cloudflared.write_text(
            "#!/usr/bin/env bash\n"
            "echo 'Quick Tunnel created at https://run.example.trycloudflare.com'\n"
            "sleep 30\n",
            encoding="utf-8",
        )
        fake_cloudflared.chmod(0o755)
        run_port = self.port + 10
        server_process = None
        try:
            run_cli(
                "server",
                "init",
                "--root",
                str(auto_root),
                "--username",
                "auto-demo",
                "--password",
                "auto-pass",
                "--storage-limit-gb",
                "0.001",
                env=self.env,
            )
            env_file.write_text(
                "\n".join(
                    [
                        f"FARE_DRIVE_SERVER_ROOT={auto_root}",
                        "FARE_DRIVE_SERVER_HOST=127.0.0.1",
                        f"FARE_DRIVE_SERVER_PORT={run_port}",
                        f"FARE_DRIVE_SERVER_LOCAL_URL=http://127.0.0.1:{run_port}",
                        f"FARE_DRIVE_CLOUDFLARED_BIN={fake_cloudflared}",
                        "FARE_DRIVE_CLOUDFLARED_WAIT_SECONDS=2",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            server_process = subprocess.Popen(
                [PYTHON, "-m", "fare_drive.cli", "server", "run"],
                cwd=REPO_ROOT,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            wait_for_port("127.0.0.1", run_port)
            time.sleep(2.5)
            state = json.loads((auto_root / ".fare-drive" / "runtime.json").read_text(encoding="utf-8"))
            self.assertEqual(state["public_url"], "https://run.example.trycloudflare.com")
            self.assertIsInstance(state["cloudflared_pid"], int)
        finally:
            if server_process is not None:
                server_process.send_signal(signal.SIGINT)
                try:
                    server_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server_process.kill()
                if server_process.stdout is not None:
                    server_process.stdout.close()
                if server_process.stderr is not None:
                    server_process.stderr.close()
            if original_env is None:
                env_file.unlink(missing_ok=True)
            else:
                env_file.write_text(original_env, encoding="utf-8")

    def test_run_prefers_public_url_assignment_when_token_exists(self) -> None:
        env_file = REPO_ROOT / ".env"
        original_env = env_file.read_text(encoding="utf-8") if env_file.exists() else None
        fake_cloudflared = self.root / "run-prefers-quick-tunnel.sh"
        auto_root = self.root / "auto-run-server-with-token"
        fake_cloudflared.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" > \"$0.args\"\n"
            "echo 'Quick Tunnel created at https://token-but-public.example.trycloudflare.com'\n"
            "sleep 30\n",
            encoding="utf-8",
        )
        fake_cloudflared.chmod(0o755)
        run_port = self.port + 20
        server_process = None
        try:
            run_cli(
                "server",
                "init",
                "--root",
                str(auto_root),
                "--username",
                "auto-demo",
                "--password",
                "auto-pass",
                "--storage-limit-gb",
                "0.001",
                env=self.env,
            )
            env_file.write_text(
                "\n".join(
                    [
                        f"FARE_DRIVE_SERVER_ROOT={auto_root}",
                        "FARE_DRIVE_SERVER_HOST=127.0.0.1",
                        f"FARE_DRIVE_SERVER_PORT={run_port}",
                        f"FARE_DRIVE_CLOUDFLARED_BIN={fake_cloudflared}",
                        "FARE_DRIVE_CLOUDFLARED_WAIT_SECONDS=2",
                        "TUNNEL_API_TOKEN=test-token",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            server_process = subprocess.Popen(
                [PYTHON, "-m", "fare_drive.cli", "server", "run"],
                cwd=REPO_ROOT,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            wait_for_port("127.0.0.1", run_port)
            time.sleep(2.5)
            state = json.loads((auto_root / ".fare-drive" / "runtime.json").read_text(encoding="utf-8"))
            self.assertEqual(state["public_url"], "https://token-but-public.example.trycloudflare.com")
            invoked_args = Path(f"{fake_cloudflared}.args").read_text(encoding="utf-8")
            self.assertIn("--url", invoked_args)
            self.assertNotIn("--token", invoked_args)
        finally:
            if server_process is not None:
                server_process.send_signal(signal.SIGINT)
                try:
                    server_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server_process.kill()
                if server_process.stdout is not None:
                    server_process.stdout.close()
                if server_process.stderr is not None:
                    server_process.stderr.close()
            if original_env is None:
                env_file.unlink(missing_ok=True)
            else:
                env_file.write_text(original_env, encoding="utf-8")

    def test_server_env_integration(self) -> None:
        env_file = REPO_ROOT / ".env"
        original_env = env_file.read_text(encoding="utf-8") if env_file.exists() else None
        env_server_root = self.root / "env-server"
        fake_cloudflared = self.root / "env-fake-cloudflared.sh"
        fake_cloudflared.write_text(
            "#!/usr/bin/env bash\n"
            "echo 'Quick Tunnel created at https://env.example.trycloudflare.com'\n"
            "sleep 30\n",
            encoding="utf-8",
        )
        fake_cloudflared.chmod(0o755)
        try:
            env_file.write_text(
                "\n".join(
                    [
                        f"FARE_DRIVE_SERVER_ROOT={env_server_root}",
                        "FARE_DRIVE_SERVER_USERNAME=env-demo",
                        "FARE_DRIVE_SERVER_PASSWORD=env-pass",
                        "FARE_DRIVE_SERVER_STORAGE_LIMIT_GB=0.002",
                        "FARE_DRIVE_SERVER_HOST=127.0.0.1",
                        f"FARE_DRIVE_SERVER_PORT={self.port + 1}",
                        f"FARE_DRIVE_SERVER_LOCAL_URL=http://127.0.0.1:{self.port + 1}",
                        f"FARE_DRIVE_CLOUDFLARED_BIN={fake_cloudflared}",
                        "FARE_DRIVE_CLOUDFLARED_WAIT_SECONDS=2",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            clean_env = self.env.copy()
            for key in list(clean_env):
                if key.startswith("FARE_DRIVE_") or key in {"TUNNEL_API_TOKEN", "CLOUDFLARE_TOKEN"}:
                    clean_env.pop(key, None)

            init = run_cli("server", "init", env=clean_env)
            self.assertIn("Initialized Fare Drive server", init.stdout)
            self.assertTrue((env_server_root / ".fare-drive" / "server.json").exists())

            status = run_cli("server", "status", env=clean_env)
            self.assertIn(str(env_server_root), status.stdout)

            tunnel = run_cli("server", "start-tunnel", env=clean_env)
            self.assertIn("https://env.example.trycloudflare.com", tunnel.stdout)

            state = json.loads((env_server_root / ".fare-drive" / "runtime.json").read_text(encoding="utf-8"))
            self.assertEqual(state["public_url"], "https://env.example.trycloudflare.com")

            token = run_cli("server", "issue-access-token", env=clean_env).stdout.strip()
            self.assertTrue(token)
            os.kill(state["cloudflared_pid"], signal.SIGTERM)
        finally:
            if original_env is None:
                env_file.unlink(missing_ok=True)
            else:
                env_file.write_text(original_env, encoding="utf-8")

    def test_faretop_smoke(self) -> None:
        run_cli(
            "client",
            "login",
            "--endpoint",
            self.endpoint,
            "--username",
            "demo",
            "--password",
            "demo-pass",
            env=self.env,
        )
        if shutil.which("script") is None:
            self.skipTest("script command is unavailable")
        completed = subprocess.run(
            ["script", "-qec", f"bash -lc \"printf q | {PYTHON} -m fare_drive.cli client faretop\"", "/dev/null"],
            cwd=REPO_ROOT,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_server_faretop_smoke(self) -> None:
        if shutil.which("script") is None:
            self.skipTest("script command is unavailable")
        completed = subprocess.run(
            [
                "script",
                "-qec",
                f"bash -lc \"printf q | {PYTHON} -m fare_drive.cli server faretop --root {self.server_root}\"",
                "/dev/null",
            ],
            cwd=REPO_ROOT,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    @staticmethod
    def _find_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])


if __name__ == "__main__":
    unittest.main()
