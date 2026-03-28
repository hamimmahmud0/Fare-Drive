from __future__ import annotations

import argparse
import curses
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .auth import hash_password, issue_bearer_token, sign_payload, verify_password, verify_signed_payload
from .utils import human_bytes, safe_extract_tar, tar_members_size


def add_parser(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="server_command", required=True)

    init_parser = subparsers.add_parser("init", help="Initialize server storage")
    init_parser.add_argument("--root")
    init_parser.add_argument("--username")
    init_parser.add_argument("--password")
    init_parser.add_argument("--storage-limit-gb", type=float)
    init_parser.set_defaults(handler=handle_init)

    run_parser = subparsers.add_parser("run", help="Run server")
    run_parser.add_argument("--root")
    run_parser.add_argument("--host")
    run_parser.add_argument("--port", type=int)
    run_parser.add_argument("--public-url")
    run_parser.add_argument("--local-url")
    run_parser.add_argument("--cloudflared-bin")
    run_parser.add_argument("--cloudflared-token-env")
    run_parser.add_argument("--wait-seconds", type=int)
    run_parser.add_argument("--no-start-tunnel", action="store_true")
    run_parser.set_defaults(handler=handle_run)

    tunnel_parser = subparsers.add_parser("start-tunnel", help="Start cloudflared tunnel")
    tunnel_parser.add_argument("--root")
    tunnel_parser.add_argument("--local-url")
    tunnel_parser.add_argument("--public-url")
    tunnel_parser.add_argument("--cloudflared-bin")
    tunnel_parser.add_argument("--token-env")
    tunnel_parser.add_argument("--wait-seconds", type=int)
    tunnel_parser.set_defaults(handler=handle_start_tunnel)

    status_parser = subparsers.add_parser("status", help="Inspect server status")
    status_parser.add_argument("--root")
    status_parser.set_defaults(handler=handle_status)

    top_parser = subparsers.add_parser("faretop", help="Terminal monitoring UI for the server")
    top_parser.add_argument("--root")
    top_parser.set_defaults(handler=handle_faretop)

    token_parser = subparsers.add_parser("issue-access-token", help="Create endpoint access token")
    token_parser.add_argument("--root")
    token_parser.add_argument("--endpoint")
    token_parser.add_argument("--expires-in", type=int)
    token_parser.set_defaults(handler=handle_issue_access_token)


@dataclass
class ServerPaths:
    root: Path

    @property
    def meta(self) -> Path:
        return self.root / ".fare-drive"

    @property
    def config(self) -> Path:
        return self.meta / "server.json"

    @property
    def sessions(self) -> Path:
        return self.meta / "sessions.json"

    @property
    def state(self) -> Path:
        return self.meta / "runtime.json"

    @property
    def tunnel_log(self) -> Path:
        return self.meta / "cloudflared.log"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def trash(self) -> Path:
        return self.root / "trash"


def handle_init(args: argparse.Namespace) -> None:
    _apply_server_env_defaults(args)
    paths = ServerPaths(Path(args.root).expanduser().resolve())
    paths.meta.mkdir(parents=True, exist_ok=True)
    paths.data.mkdir(parents=True, exist_ok=True)
    paths.trash.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_urlsafe(32)
    payload = {
        "storage_limit_bytes": int(args.storage_limit_gb * 1024**3),
        "users": {args.username: hash_password(args.password)},
        "share_secret": secret,
        "endpoint_token_secret": secrets.token_urlsafe(32),
        "created_at": time.time(),
    }
    _save_json(paths.config, payload)
    _save_json(paths.sessions, {})
    _save_json(paths.state, {"public_url": "", "cloudflared_pid": None, "uptime_started_at": None})
    print(f"Initialized Fare Drive server at {paths.root}")


def handle_run(args: argparse.Namespace) -> None:
    _apply_server_env_defaults(args)
    paths = ServerPaths(Path(args.root).expanduser().resolve())
    config = _load_json(paths.config)
    runtime = _load_json(paths.state, {})
    tunnel_process: subprocess.Popen[str] | None = None
    public_url = args.public_url or runtime.get("public_url", "")
    if not args.no_start_tunnel:
        tunnel_result = _start_cloudflared(paths, args, allow_missing_local_url=True, raise_on_failure=False)
        if tunnel_result is not None:
            tunnel_process, public_url = tunnel_result

    server = FareDriveHTTPServer((args.host, args.port), FareDriveHandler)
    server.paths = paths
    server.config = config
    server.public_url = public_url
    server.sessions_lock = threading.Lock()
    server.sessions = _load_json(paths.sessions, {})
    server.metrics_lock = threading.Lock()
    server.metrics = {
        "bytes_in": 0,
        "bytes_out": 0,
        "started_at": time.time(),
        "connected_clients": set(),
    }
    latest_state = _load_json(paths.state, {})
    latest_state["uptime_started_at"] = server.metrics["started_at"]
    _save_json(paths.state, latest_state)
    if public_url:
        print(f"Serving Fare Drive on http://{args.host}:{args.port} with public URL {public_url}")
    else:
        print(f"Serving Fare Drive on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    finally:
        if tunnel_process is not None and tunnel_process.poll() is None:
            tunnel_process.terminate()
        latest_state = _load_json(paths.state, {})
        if tunnel_process is not None:
            latest_state["cloudflared_pid"] = None
        latest_state["uptime_started_at"] = None
        _save_json(paths.state, latest_state)


def handle_start_tunnel(args: argparse.Namespace) -> None:
    _apply_server_env_defaults(args)
    paths = ServerPaths(Path(args.root).expanduser().resolve())
    result = _start_cloudflared(paths, args)
    if result is None:
        raise SystemExit("Unable to start cloudflared without a local URL")
    process, public_url = result
    if public_url:
        print(f"Started cloudflared with pid {process.pid} at {public_url}")
    else:
        print(f"Started cloudflared with pid {process.pid}")


def handle_status(args: argparse.Namespace) -> None:
    _apply_server_env_defaults(args)
    paths = ServerPaths(Path(args.root).expanduser().resolve())
    print(json.dumps(_server_status_payload(paths), indent=2))


def handle_faretop(args: argparse.Namespace) -> None:
    _apply_server_env_defaults(args)
    paths = ServerPaths(Path(args.root).expanduser().resolve())

    def draw(screen: curses.window) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.nodelay(True)
        while True:
            payload = _server_status_payload(paths)
            uptime_started_at = payload.get("uptime_started_at")
            uptime_seconds = int(time.time() - uptime_started_at) if uptime_started_at else 0
            lines = [
                "Faretop Server",
                f"Drive root: {payload['root']}",
                f"Drive status: {'online' if uptime_started_at else 'idle'}",
                f"Storage: {payload['storage_used_human']} / {payload['storage_limit_human']}",
                f"Trash size: {payload['trash_used_human']}",
                f"Trash items: {payload['trash_items']}",
                f"Public URL: {payload.get('public_url') or 'not set'}",
                f"Cloudflared PID: {payload.get('cloudflared_pid') or 'not running'}",
                f"Uptime: {uptime_seconds}s",
                "",
                "Press q to quit.",
            ]
            screen.erase()
            for row, line in enumerate(lines):
                try:
                    screen.addstr(row, 0, line)
                except curses.error:
                    continue
            screen.refresh()
            key = screen.getch()
            if key in (ord("q"), ord("Q")):
                break
            time.sleep(1)

    curses.wrapper(draw)


def handle_issue_access_token(args: argparse.Namespace) -> None:
    _apply_server_env_defaults(args)
    paths = ServerPaths(Path(args.root).expanduser().resolve())
    config = _load_json(paths.config)
    runtime = _load_json(paths.state, {})
    endpoint = args.endpoint.rstrip("/") if args.endpoint else runtime.get("public_url", "").rstrip("/")
    if not endpoint:
        raise SystemExit("No endpoint provided and no public_url is stored in runtime state")
    payload = {
        "endpoint": endpoint,
        "exp": int(time.time()) + args.expires_in,
        "type": "endpoint",
    }
    print(sign_payload(payload, config["endpoint_token_secret"]))


class FareDriveHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    paths: ServerPaths
    config: dict
    public_url: str
    sessions: dict
    sessions_lock: threading.Lock
    metrics: dict
    metrics_lock: threading.Lock


class FareDriveHandler(BaseHTTPRequestHandler):
    server: FareDriveHTTPServer

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/status":
            self._handle_status()
        elif parsed.path == "/api/get":
            self._handle_get(parse_qs(parsed.query))
        elif parsed.path.startswith("/s/"):
            self._handle_share_link(parsed.path.removeprefix("/s/"))
        else:
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/login":
            self._handle_login()
        elif parsed.path == "/api/login-token":
            self._handle_login_token()
        elif parsed.path == "/api/put":
            self._handle_put(parse_qs(parsed.query))
        elif parsed.path == "/api/delete":
            self._handle_delete()
        elif parsed.path == "/api/share":
            self._handle_share()
        elif parsed.path == "/api/sync":
            self._handle_sync()
        else:
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def log_message(self, format: str, *args) -> None:
        return

    def _handle_login(self) -> None:
        payload = self._read_json()
        username = payload.get("username", "")
        password = payload.get("password", "")
        stored = self.server.config["users"].get(username)
        if not stored or not verify_password(password, stored):
            self._send_json({"error": "Invalid credentials"}, HTTPStatus.UNAUTHORIZED)
            return
        token = issue_bearer_token(username)
        with self.server.sessions_lock:
            self.server.sessions[token] = {"username": username, "created_at": time.time()}
            _save_json(self.server.paths.sessions, self.server.sessions)
        self._send_json({"token": token, "endpoint": self.server.public_url or self._local_endpoint()})

    def _handle_login_token(self) -> None:
        payload = self._read_json()
        token = payload.get("access_token", "")
        try:
            data = verify_signed_payload(token, self.server.config["endpoint_token_secret"])
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.UNAUTHORIZED)
            return
        self._send_json({"endpoint": data["endpoint"], "access_token": token})

    def _handle_status(self) -> None:
        auth = self._authenticate()
        if auth is None:
            return
        if auth.startswith("share:"):
            self._send_json({"error": "Share token cannot inspect server status"}, HTTPStatus.FORBIDDEN)
            return
        usage = _dir_size(self.server.paths.data)
        with self.server.metrics_lock:
            metrics = dict(self.server.metrics)
            metrics["connected_clients"] = sorted(metrics["connected_clients"])
        payload = {
            "storage_used_bytes": usage,
            "storage_limit_bytes": self.server.config["storage_limit_bytes"],
            "storage_used_human": human_bytes(usage),
            "storage_limit_human": human_bytes(self.server.config["storage_limit_bytes"]),
            "uptime_seconds": int(time.time() - metrics["started_at"]),
            "bytes_in": metrics["bytes_in"],
            "bytes_out": metrics["bytes_out"],
            "connected_clients": metrics["connected_clients"],
            "public_url": self.server.public_url,
            "drive_status": "online",
        }
        self._send_json(payload)

    def _handle_put(self, query: dict[str, list[str]]) -> None:
        auth = self._authenticate()
        if auth is None:
            return
        if auth.startswith("share:"):
            self._send_json({"error": "Share token cannot upload files"}, HTTPStatus.FORBIDDEN)
            return
        try:
            relative_path = self._safe_relative(query.get("path", [""])[0])
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        is_tar = query.get("archive", ["0"])[0] == "1"
        content_length = int(self.headers.get("Content-Length", "0"))
        payload = self.rfile.read(content_length)
        current_usage = _dir_size(self.server.paths.data)
        payload_size = len(payload)
        if is_tar:
            try:
                with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
                    payload_size = tar_members_size(tar)
            except tarfile.TarError:
                self._send_json({"error": "Invalid archive upload"}, HTTPStatus.BAD_REQUEST)
                return
        if current_usage + payload_size > self.server.config["storage_limit_bytes"]:
            self._send_json({"error": "Storage limit exceeded"}, HTTPStatus.CONFLICT)
            return
        target = self.server.paths.data / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if is_tar:
            target.mkdir(parents=True, exist_ok=True)
            try:
                with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
                    safe_extract_tar(tar, target)
            except (tarfile.TarError, ValueError) as exc:
                shutil.rmtree(target, ignore_errors=True)
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
        else:
            target.write_bytes(payload)
        self._track_transfer(auth, len(payload), 0)
        self._send_json({"ok": True, "path": str(relative_path)})

    def _handle_get(self, query: dict[str, list[str]]) -> None:
        auth = self._authenticate(required_share_path=query.get("path", [""])[0] or None)
        if auth is None:
            return
        try:
            relative_path = self._safe_relative(query.get("path", [""])[0])
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        source = self.server.paths.data / relative_path
        if not source.exists():
            self._send_json({"error": "Missing path"}, HTTPStatus.NOT_FOUND)
            return
        if source.is_dir():
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
                tar.add(source, arcname=source.name)
            payload = buffer.getvalue()
            filename = f"{source.name}.tar.gz"
            content_type = "application/gzip"
        else:
            payload = source.read_bytes()
            filename = source.name
            content_type = "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-FareDrive-Name", filename)
        self.send_header("X-FareDrive-Directory", "1" if source.is_dir() else "0")
        self.end_headers()
        self.wfile.write(payload)
        self._track_transfer(auth, 0, len(payload))

    def _handle_delete(self) -> None:
        auth = self._authenticate()
        if auth is None:
            return
        if auth.startswith("share:"):
            self._send_json({"error": "Token cannot delete files"}, HTTPStatus.FORBIDDEN)
            return
        payload = self._read_json()
        try:
            relative_path = self._safe_relative(payload.get("path", ""))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        source = self.server.paths.data / relative_path
        if not source.exists():
            self._send_json({"error": "Missing path"}, HTTPStatus.NOT_FOUND)
            return
        trash_name = f"{int(time.time())}_{source.name}"
        target = self.server.paths.trash / trash_name
        shutil.move(str(source), str(target))
        self._track_transfer(auth, 0, 0)
        self._send_json({"ok": True, "trash_path": str(target)})

    def _handle_share(self) -> None:
        auth = self._authenticate()
        if auth is None:
            return
        if auth.startswith("share:"):
            self._send_json({"error": "Token cannot create shares"}, HTTPStatus.FORBIDDEN)
            return
        payload = self._read_json()
        try:
            relative_path = self._safe_relative(payload.get("path", ""))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        expires_in = int(payload.get("expires_in", 3600))
        token = sign_payload(
            {
                "path": str(relative_path),
                "exp": int(time.time()) + expires_in,
                "type": "share",
                "endpoint": self.server.public_url or self._local_endpoint(),
            },
            self.server.config["share_secret"],
        )
        share_base = self.server.public_url or self._local_endpoint()
        self._send_json({"share_token": token, "share_url": f"{share_base}/s/{token}"})

    def _handle_sync(self) -> None:
        auth = self._authenticate()
        if auth is None:
            return
        if auth.startswith("share:"):
            self._send_json({"error": "Share token cannot synchronize metadata"}, HTTPStatus.FORBIDDEN)
            return
        entries = []
        for path in sorted(self.server.paths.data.rglob("*")):
            entries.append(
                {
                    "path": str(path.relative_to(self.server.paths.data)),
                    "is_dir": path.is_dir(),
                    "size": 0 if path.is_dir() else path.stat().st_size,
                    "mtime": path.stat().st_mtime,
                }
            )
        self._track_transfer(auth, 0, 0)
        self._send_json({"entries": entries})

    def _handle_share_link(self, token: str) -> None:
        try:
            payload = verify_signed_payload(token, self.server.config["share_secret"])
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.UNAUTHORIZED)
            return
        relative_path = payload["path"]
        self.headers["Authorization"] = f"Bearer {token}"
        self._handle_get({"path": [relative_path]})

    def _authenticate(self, required_share_path: str | None = None) -> str | None:
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.removeprefix("Bearer ").strip()
            with self.server.sessions_lock:
                session = self.server.sessions.get(token)
            if session:
                return session["username"]
            try:
                payload = verify_signed_payload(token, self.server.config["share_secret"])
            except ValueError:
                pass
            else:
                if required_share_path is not None and payload["path"] != str(self._safe_relative(required_share_path)):
                    self._send_json({"error": "Share token is not valid for this path"}, HTTPStatus.FORBIDDEN)
                    return None
                return f"share:{payload['path']}"
            try:
                payload = verify_signed_payload(token, self.server.config["endpoint_token_secret"])
            except ValueError:
                self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return None
            return f"endpoint:{payload['endpoint']}"
        self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
        return None

    def _safe_relative(self, value: str) -> Path:
        cleaned = Path(value.strip("/"))
        if cleaned == Path(".") or not str(cleaned):
            raise ValueError("Path is required")
        if cleaned.is_absolute() or ".." in cleaned.parts:
            raise ValueError("Parent traversal is not allowed")
        return cleaned

    def _read_json(self) -> dict:
        content_length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(content_length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _track_transfer(self, username: str, bytes_in: int, bytes_out: int) -> None:
        client = self.client_address[0]
        with self.server.metrics_lock:
            self.server.metrics["bytes_in"] += bytes_in
            self.server.metrics["bytes_out"] += bytes_out
            self.server.metrics["connected_clients"].add(f"{username}@{client}")

    def _local_endpoint(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"


def _dir_size(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for path in root.rglob("*"):
        if path.is_file():
            total += path.stat().st_size
    return total


def _load_json(path: Path, default: dict | None = None) -> dict:
    if not path.exists():
        return {} if default is None else default
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def _server_status_payload(paths: ServerPaths) -> dict:
    config = _load_json(paths.config)
    state = _load_json(paths.state, {})
    usage = _dir_size(paths.data)
    trash_usage = _dir_size(paths.trash)
    trash_items = sum(1 for path in paths.trash.rglob("*") if path.is_file()) if paths.trash.exists() else 0
    return {
        "root": str(paths.root),
        "storage_used_bytes": usage,
        "storage_limit_bytes": config["storage_limit_bytes"],
        "storage_used_human": human_bytes(usage),
        "storage_limit_human": human_bytes(config["storage_limit_bytes"]),
        "trash_used_bytes": trash_usage,
        "trash_used_human": human_bytes(trash_usage),
        "trash_items": trash_items,
        "public_url": state.get("public_url", ""),
        "cloudflared_pid": state.get("cloudflared_pid"),
        "uptime_started_at": state.get("uptime_started_at"),
    }


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _apply_server_env_defaults(args: argparse.Namespace) -> None:
    _load_env_file(Path.cwd() / ".env")
    args.root = _env_value(args.root, "FARE_DRIVE_SERVER_ROOT")
    args.username = _env_value(getattr(args, "username", None), "FARE_DRIVE_SERVER_USERNAME")
    args.password = _env_value(getattr(args, "password", None), "FARE_DRIVE_SERVER_PASSWORD")
    args.storage_limit_gb = _env_number(getattr(args, "storage_limit_gb", None), "FARE_DRIVE_SERVER_STORAGE_LIMIT_GB", 10.0)
    args.host = _env_value(getattr(args, "host", None), "FARE_DRIVE_SERVER_HOST", "0.0.0.0")
    args.port = _env_int(getattr(args, "port", None), "FARE_DRIVE_SERVER_PORT", 8765)
    args.public_url = _env_value(getattr(args, "public_url", None), "FARE_DRIVE_SERVER_PUBLIC_URL", "")
    args.local_url = _env_value(getattr(args, "local_url", None), "FARE_DRIVE_SERVER_LOCAL_URL", "")
    if not args.local_url and args.host and args.port:
        args.local_url = f"http://{args.host}:{args.port}"
    args.cloudflared_bin = _env_value(getattr(args, "cloudflared_bin", None), "FARE_DRIVE_CLOUDFLARED_BIN", "cloudflared")
    args.token_env = _env_value(getattr(args, "token_env", None), "FARE_DRIVE_TUNNEL_TOKEN_ENV", "CLOUDFLARE_TOKEN")
    args.cloudflared_token_env = _env_value(
        getattr(args, "cloudflared_token_env", None),
        "FARE_DRIVE_TUNNEL_TOKEN_ENV",
        "CLOUDFLARE_TOKEN",
    )
    args.wait_seconds = _env_int(getattr(args, "wait_seconds", None), "FARE_DRIVE_CLOUDFLARED_WAIT_SECONDS", 15)
    args.no_start_tunnel = bool(getattr(args, "no_start_tunnel", False))
    args.endpoint = _env_value(getattr(args, "endpoint", None), "FARE_DRIVE_SERVER_PUBLIC_URL", "")
    args.expires_in = _env_int(getattr(args, "expires_in", None), "FARE_DRIVE_ACCESS_TOKEN_EXPIRES_IN", 3600)
    _require_server_args(args)


def _require_server_args(args: argparse.Namespace) -> None:
    command = getattr(args, "server_command", "")
    requirements = {
        "init": ["root", "username", "password"],
        "run": ["root"],
        "start-tunnel": ["root", "local_url"],
        "status": ["root"],
        "faretop": ["root"],
        "issue-access-token": ["root"],
    }
    missing = [name for name in requirements.get(command, []) if not getattr(args, name, None)]
    if missing:
        raise SystemExit(f"Missing required server settings: {', '.join(missing)}")


def _env_value(cli_value: object, env_name: str, default: str | None = None) -> str:
    if cli_value not in (None, ""):
        return str(cli_value)
    env_value = os.environ.get(env_name)
    if env_value not in (None, ""):
        return env_value
    return "" if default is None else default


def _env_int(cli_value: object, env_name: str, default: int) -> int:
    if cli_value not in (None, ""):
        return int(cli_value)
    env_value = os.environ.get(env_name)
    if env_value not in (None, ""):
        return int(env_value)
    return default


def _env_number(cli_value: object, env_name: str, default: float) -> float:
    if cli_value not in (None, ""):
        return float(cli_value)
    env_value = os.environ.get(env_name)
    if env_value not in (None, ""):
        return float(env_value)
    return default


def _wait_for_cloudflare_url(log_path: Path, wait_seconds: int) -> str:
    deadline = time.time() + max(wait_seconds, 0)
    while time.time() <= deadline:
        if log_path.exists():
            text = log_path.read_text(encoding="utf-8", errors="replace")
            urls = [match.rstrip(".,)") for match in re.findall(r"https://\S+", text)]
            for url in urls:
                if "trycloudflare.com" in url:
                    return url
            for url in urls:
                if "cloudflare.com" not in url:
                    return url
        time.sleep(0.5)
    return ""


def _start_cloudflared(
    paths: ServerPaths,
    args: argparse.Namespace,
    *,
    allow_missing_local_url: bool = False,
    raise_on_failure: bool = True,
) -> tuple[subprocess.Popen[str], str] | None:
    token_env_name = args.cloudflared_token_env or args.token_env
    token = os.environ.get(token_env_name, "") or os.environ.get("TUNNEL_API_TOKEN", "")
    local_url = args.local_url or f"http://{args.host}:{args.port}"
    if not token and not local_url:
        if allow_missing_local_url:
            return None
        raise SystemExit("Missing local URL for quick tunnel startup")
    use_named_tunnel = bool(token and args.public_url)
    if use_named_tunnel:
        command = [args.cloudflared_bin, "tunnel", "--no-autoupdate", "run", "--token", token]
    else:
        command = [args.cloudflared_bin, "tunnel", "--no-autoupdate", "--url", local_url]
    log_handle = paths.tunnel_log.open("w", encoding="utf-8")
    try:
        process = subprocess.Popen(command, stdout=log_handle, stderr=subprocess.STDOUT, text=True)
    except FileNotFoundError:
        log_handle.close()
        if raise_on_failure:
            raise SystemExit(f"cloudflared binary not found: {args.cloudflared_bin}") from None
        return None
    public_url = args.public_url or _wait_for_cloudflare_url(paths.tunnel_log, args.wait_seconds)
    state = _load_json(paths.state, {})
    state["cloudflared_pid"] = process.pid
    state["public_url"] = public_url
    _save_json(paths.state, state)
    return process, public_url
