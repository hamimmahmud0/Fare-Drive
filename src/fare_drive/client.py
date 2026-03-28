from __future__ import annotations

import argparse
import base64
import curses
import getpass
import json
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import ClientSession
from .utils import list_relative_files, safe_extract_tar


def add_parser(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="client_command", required=True)

    login = subparsers.add_parser("login", help="Login with username and password")
    login.add_argument("--endpoint", required=True)
    login.add_argument("--username", required=True)
    login.add_argument("--password")
    login.set_defaults(handler=handle_login)

    token_login = subparsers.add_parser("login-token", help="Login with access token")
    token_login.add_argument("--access-token", required=True)
    token_login.set_defaults(handler=handle_login_token)

    put = subparsers.add_parser("put", help="Upload a file or directory")
    put.add_argument("source")
    put.add_argument("--remote-path", default="")
    put.set_defaults(handler=handle_put)

    get = subparsers.add_parser("get", help="Download a file or directory")
    get.add_argument("remote_path")
    get.add_argument("--output", default=".")
    get.set_defaults(handler=handle_get)

    delete = subparsers.add_parser("delete", help="Delete a file or directory into trash")
    delete.add_argument("remote_path")
    delete.set_defaults(handler=handle_delete)

    share = subparsers.add_parser("share", help="Create a share token")
    share.add_argument("remote_path")
    share.add_argument("--expires-in", type=int, default=3600)
    share.set_defaults(handler=handle_share)

    sync = subparsers.add_parser("sync", help="List remote state")
    sync.add_argument("--output")
    sync.add_argument("--watch-seconds", type=int, default=0)
    sync.set_defaults(handler=handle_sync)

    status = subparsers.add_parser("status", help="Show remote status")
    status.set_defaults(handler=handle_status)

    top = subparsers.add_parser("faretop", help="Terminal monitoring UI")
    top.set_defaults(handler=handle_faretop)


def handle_login(args: argparse.Namespace) -> None:
    password = args.password or getpass.getpass("Password: ")
    payload = _request_json(
        f"{args.endpoint.rstrip('/')}/api/login",
        {"username": args.username, "password": password},
        method="POST",
    )
    session = ClientSession(endpoint=payload["endpoint"], username=args.username, bearer_token=payload["token"])
    session.save()
    print(f"Logged in to {session.endpoint} as {session.username}")


def handle_login_token(args: argparse.Namespace) -> None:
    parts = args.access_token.split(".")
    if len(parts) < 2:
        raise SystemExit("Invalid access token")
    # Endpoint tokens carry the endpoint in the unsigned payload segment, so the
    # client can discover where to connect before it has server-side context.
    raw = parts[0] + "=" * (-len(parts[0]) % 4)
    endpoint = json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))["endpoint"]
    session = ClientSession(endpoint=endpoint, username="", bearer_token="", access_token=args.access_token)
    session.save()
    print(f"Stored token login for {endpoint}")


def handle_put(args: argparse.Namespace) -> None:
    session = _require_session()
    source = Path(args.source).expanduser().resolve()
    remote_name = args.remote_path or source.name
    if source.is_dir():
        payload = _pack_directory(source)
        query = urllib.parse.urlencode({"path": remote_name, "archive": "1"})
    else:
        payload = source.read_bytes()
        query = urllib.parse.urlencode({"path": remote_name})
    _request_json(
        f"{session.endpoint}/api/put?{query}",
        payload,
        method="POST",
        headers={"Content-Type": "application/octet-stream", **_auth_header(session)},
        expect_json=True,
    )
    print(f"Uploaded {source} to {remote_name}")


def handle_get(args: argparse.Namespace) -> None:
    session = _require_session()
    request = urllib.request.Request(
        f"{session.endpoint}/api/get?{urllib.parse.urlencode({'path': args.remote_path})}",
        headers=_auth_header(session),
        method="GET",
    )
    with urllib.request.urlopen(request) as response:
        payload = response.read()
        is_dir = response.headers.get("X-FareDrive-Directory") == "1"
        name = response.headers.get("X-FareDrive-Name", Path(args.remote_path).name)
    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    if is_dir:
        _unpack_directory(payload, output_dir)
    else:
        (output_dir / name).write_bytes(payload)
    print(f"Downloaded {args.remote_path} into {output_dir}")


def handle_delete(args: argparse.Namespace) -> None:
    session = _require_session()
    response = _request_json(
        f"{session.endpoint}/api/delete",
        {"path": args.remote_path},
        method="POST",
        headers=_auth_header(session),
    )
    print(f"Moved {args.remote_path} to trash at {response['trash_path']}")


def handle_share(args: argparse.Namespace) -> None:
    session = _require_session()
    response = _request_json(
        f"{session.endpoint}/api/share",
        {"path": args.remote_path, "expires_in": args.expires_in},
        method="POST",
        headers=_auth_header(session),
    )
    print(json.dumps(response, indent=2))


def handle_sync(args: argparse.Namespace) -> None:
    session = _require_session()
    if args.watch_seconds and not args.output:
        raise SystemExit("--watch-seconds requires --output")
    while True:
        response = _request_json(f"{session.endpoint}/api/sync", {}, method="POST", headers=_auth_header(session))
        if args.output:
            output_dir = Path(args.output).expanduser().resolve()
            _sync_remote_to_local(session, response["entries"], output_dir)
            print(f"Synchronized {len(response['entries'])} entries into {output_dir}")
        else:
            print(json.dumps(response, indent=2))
        if args.watch_seconds <= 0:
            break
        time.sleep(args.watch_seconds)


def handle_status(args: argparse.Namespace) -> None:
    session = _require_session()
    response = _request_json(f"{session.endpoint}/api/status", None, method="GET", headers=_auth_header(session))
    print(json.dumps(response, indent=2))


def handle_faretop(args: argparse.Namespace) -> None:
    session = _require_session()

    def draw(screen: curses.window) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.nodelay(True)
        while True:
            try:
                payload = _request_json(
                    f"{session.endpoint}/api/status",
                    None,
                    method="GET",
                    headers=_auth_header(session),
                )
            except Exception as exc:  # pragma: no cover - UI fallback
                payload = {"drive_status": f"error: {exc}"}
            screen.erase()
            lines = [
                "Faretop",
                f"Drive status: {payload.get('drive_status', 'unknown')}",
                f"Storage: {payload.get('storage_used_human', '?')} / {payload.get('storage_limit_human', '?')}",
                f"Upstream bytes: {payload.get('bytes_in', 0)}",
                f"Downstream bytes: {payload.get('bytes_out', 0)}",
                f"Connected clients: {', '.join(payload.get('connected_clients', [])) or 'none'}",
                f"Uptime: {payload.get('uptime_seconds', 0)}s",
                f"Endpoint: {payload.get('public_url', session.endpoint)}",
                "",
                "Press q to quit.",
            ]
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


def _require_session() -> ClientSession:
    session = ClientSession.load()
    if not session.endpoint or not (session.bearer_token or session.access_token):
        raise SystemExit("No active Fare Drive client session. Run client login first.")
    return session


def _auth_header(session: ClientSession) -> dict[str, str]:
    token = session.bearer_token or session.access_token
    return {"Authorization": f"Bearer {token}"}


def _request_json(
    url: str,
    payload: dict | bytes | None,
    *,
    method: str,
    headers: dict[str, str] | None = None,
    expect_json: bool = True,
) -> dict:
    body: bytes | None
    request_headers = headers.copy() if headers else {}
    if isinstance(payload, bytes):
        body = payload
    elif payload is None:
        body = None
    else:
        body = json.dumps(payload).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        message = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Request failed: {exc.code} {message}") from exc
    if not expect_json:
        return {}
    return json.loads(raw.decode("utf-8"))


def _sync_remote_to_local(session: ClientSession, entries: list[dict], output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    remote_files = {item["path"]: item for item in entries if not item["is_dir"]}
    local_files = {str(path): path for path in list_relative_files(output)}

    for remote_path in sorted(remote_files):
        destination = output / remote_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        request = urllib.request.Request(
            f"{session.endpoint}/api/get?{urllib.parse.urlencode({'path': remote_path})}",
            headers=_auth_header(session),
            method="GET",
        )
        with urllib.request.urlopen(request) as response:
            destination.write_bytes(response.read())

    for extra_path, relative in local_files.items():
        if extra_path not in remote_files:
            (output / relative).unlink()

    for directory in sorted(output.rglob("*"), reverse=True):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()


def _pack_directory(source: Path) -> bytes:
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        # Archive children rather than nesting an extra top-level directory.
        for child in source.iterdir():
            tar.add(child, arcname=child.name)
    return buffer.getvalue()


def _unpack_directory(payload: bytes, destination: Path) -> None:
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        safe_extract_tar(tar, destination)
