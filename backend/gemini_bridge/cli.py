"""Owner command line for local project registration and service startup."""
import argparse
import contextlib
import json
import os
import re
import secrets
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .reply_cli import add_reply_arguments, submit_reply
from .settings import port_number, read_json, state_dir, state_lock, validate_origin, write_json

EMPTY = {"default": None, "projects": {}}
NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
TUNNEL_URL = re.compile(rb"https://[a-z0-9-]+\.trycloudflare\.com")


def config(directory):
    return read_json(directory / "projects.json", EMPTY)


def init(directory):
    path = directory / "projects.json"
    if not path.exists():
        write_json(path, EMPTY)
    print(directory)


def registered_tasks(path):
    entries = json.loads(path.read_text(encoding="utf-8")) if path else {}
    if not isinstance(entries, dict):
        raise ValueError("The task file must contain an object keyed by task name.")
    for name, task in entries.items():
        if not NAME.fullmatch(name) or not isinstance(task, dict) or set(task) - {"argv", "timeout", "artifacts"}:
            raise ValueError(f"Invalid task configuration for {name!r}.")
        argv = task.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or "\0" in arg for arg in argv):
            raise ValueError(f"{name!r} requires a non-empty argv string array.")
        timeout = task.setdefault("timeout", 120)
        artifact_name = task.setdefault("artifacts", "outputs/{tag}")
        if not isinstance(artifact_name, str):
            raise ValueError(f"{name!r} requires a project-relative artifact path.")
        artifacts = Path(artifact_name)
        if type(timeout) is not int or not 1 <= timeout <= 3600 or artifacts.is_absolute() or ".." in artifacts.parts:
            raise ValueError(f"{name!r} requires a 1–3600 second timeout and a project-relative artifact path.")
    return entries


def edit_projects(directory, args):
    from .files import build_path_guard
    from .workspace_admin import workspace_root

    registry = config(directory)
    projects = registry["projects"]
    if args.command == "add":
        guard, protected = build_path_guard(None if os.name == "nt" else Path("/"), directory)
        if os.name == "nt":
            from .platform_files import validate_windows_path
            validate_windows_path(args.path)
        root = workspace_root(str(args.path.expanduser().absolute()), guard, protected)
        name = args.name or re.sub(r"[^a-zA-Z0-9_-]+", "-", root.name).strip("-") or "project"
        if not NAME.fullmatch(name):
            raise ValueError("Project IDs use 1–64 letters, digits, hyphens, or underscores.")
        if name in projects and not args.replace:
            raise ValueError(f"{name!r} is already registered. Pass --replace to update it.")
        for other, spec in projects.items():
            other_root = Path(spec["root"])
            if other != name and (root.is_relative_to(other_root) or other_root.is_relative_to(root)):
                raise ValueError(f"Project would overlap with {other!r}.")
        projects[name] = {
            "root": str(root), "instructions": [], "tasks": registered_tasks(args.tasks_file),
        }
        if args.default or registry["default"] is None:
            registry["default"] = name
    else:
        name = args.name
        if name not in projects:
            raise ValueError(f"Unknown project {name!r}.")
        del projects[name]
        if registry["default"] == name:
            registry["default"] = next(iter(projects), None)
    write_json(directory / "projects.json", registry)
    print(name)


def _find_cloudflared():
    found = shutil.which("cloudflared")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            Path(sys.executable).resolve().parents[1] / "bin" / "cloudflared.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "GeminiBridge" / "install" / "bin" / "cloudflared.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    return None


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def quick_tunnel_protocol_args():
    """Transport flags for the Quick Tunnel, defaulting to TCP instead of QUIC.

    Quick Tunnels default to QUIC. Behind a TUN-mode proxy or a firewall that
    drops UDP to the Cloudflare edge, the tunnel keeps logging
    "failed to dial to edge with quic: timeout: no recent network activity" and
    never comes up, or dies minutes after connecting. TCP/443 (http2) survives
    those networks, so it is the default here. Set
    GEMINI_BRIDGE_TUNNEL_PROTOCOL=quic to opt back into QUIC, or =auto to let
    cloudflared decide.
    """
    protocol = (os.environ.get("GEMINI_BRIDGE_TUNNEL_PROTOCOL") or "http2").strip().casefold()
    if protocol in ("http2", "quic"):
        return ["--protocol", protocol]
    return []


def stop_tunnel_process(proc):
    """优雅终止 cloudflared 子进程。"""
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def start_quick_tunnel_process(port, *, stop_event=None):
    """静默启动 Cloudflare Quick Tunnel，返回 (origin_url, proc)。"""
    executable = _find_cloudflared()
    if executable is None:
        raise ValueError("未找到 cloudflared，请先安装并加入 PATH。")
    proc = subprocess.Popen(
        [executable, "tunnel", "--no-autoupdate", "--config", os.devnull,
         "--url", f"http://127.0.0.1:{port}", *quick_tunnel_protocol_args()],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
    try:
        result = queue.Queue(maxsize=1)

        def drain():
            tail = b""
            reported = False
            while chunk := proc.stdout.read1(4096):
                if not reported:
                    tail = (tail + chunk)[-16384:]
                    match = TUNNEL_URL.search(tail)
                    if match:
                        result.put((match.group().decode(), None))
                        reported = True
            if not reported:
                result.put((None, tail[-500:].decode(errors="replace")))

        threading.Thread(target=drain, daemon=True).start()
        deadline = time.monotonic() + 45
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Quick Tunnel startup cancelled.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("等待 Cloudflare 临时隧道地址超时，请检查网络连接后重试。")
            try:
                url, error = result.get(timeout=min(remaining, 0.1) if stop_event is not None else remaining)
                break
            except queue.Empty:
                continue
        if error is not None:
            if "429" in error or "Too Many Requests" in error:
                raise ValueError(
                    "Cloudflare 免费临时隧道申请过于频繁（HTTP 429 限流），请等待 15–30 秒后重试，或在高级选项配置固定隧道 Token。"
                )
            raise ValueError("cloudflared 未返回隧道地址：" + error.strip())
        return url, proc
    except BaseException:
        stop_tunnel_process(proc)
        raise


def start_named_tunnel_process(token, origin, port):
    """静默启动 Cloudflare Named Tunnel，返回 (validated_origin, proc)。"""
    cleaned_token = (token or "").strip()
    if not cleaned_token:
        raise ValueError("Named Tunnel 需要提供非空的 --tunnel-token（或 GEMINI_BRIDGE_TUNNEL_TOKEN）。")
    validated = validate_origin(origin, port)
    if not validated.startswith("https://"):
        raise ValueError("使用 --tunnel-token 固定隧道时，必须同时指定 --origin https://<你的域名>。")
    executable = _find_cloudflared()
    if executable is None:
        raise ValueError("未找到 cloudflared，请先安装并加入 PATH（Windows 可运行 winget install Cloudflare.cloudflared）。")
    env = os.environ.copy()
    env["TUNNEL_TOKEN"] = cleaned_token
    proc = subprocess.Popen(
        [executable, "tunnel", "--no-autoupdate", *quick_tunnel_protocol_args(), "run"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
    try:
        tail = bytearray()

        def drain():
            while chunk := proc.stdout.read1(4096):
                tail.extend(chunk)
                if len(tail) > 8192:
                    del tail[:-8192]

        threading.Thread(target=drain, daemon=True).start()
        deadline = threading.Event()
        for _ in range(15):
            if proc.poll() is not None:
                detail = tail[-500:].decode(errors="replace").strip()
                raise ValueError("cloudflared Named Tunnel 启动失败：" + (detail or f"exit {proc.returncode}"))
            deadline.wait(0.1)
        return validated, proc
    except BaseException:
        stop_tunnel_process(proc)
        raise


@contextlib.contextmanager
def quick_tunnel(port):
    url, proc = start_quick_tunnel_process(port)
    try:
        yield url, proc
    finally:
        stop_tunnel_process(proc)


@contextlib.contextmanager
def named_tunnel(token, origin, port):
    """启动 Cloudflare Named Tunnel，配合固定 HTTPS 域名使用，避免重启换址。"""
    validated, proc = start_named_tunnel_process(token, origin, port)
    try:
        yield validated, proc
    finally:
        stop_tunnel_process(proc)


def _resolve_tunnel_context(mode, args, port):
    origin_arg = getattr(args, "origin", None) or os.environ.get("GEMINI_BRIDGE_ORIGIN")
    token_arg = getattr(args, "tunnel_token", None) or os.environ.get("GEMINI_BRIDGE_TUNNEL_TOKEN")
    if mode == "tunnel":
        if token_arg:
            return named_tunnel(token_arg, origin_arg, port)
        return quick_tunnel(port)
    return contextlib.nullcontext((validate_origin(origin_arg, port), None))


def run(directory, args, *, mode=None, on_ready=None, stop_event=None, external_tunnel=None):
    from .owner_auth import ensure_secret_url_token
    from .service import server

    run_mode = mode or args.command
    auth_mode = getattr(args, "auth", None) or "oauth"
    if auth_mode not in ("oauth", "secret-url", "none"):
        raise ValueError(f"Unsupported auth mode: {auth_mode!r}")
    host = (getattr(args, "host", None) or "127.0.0.1").strip()
    port = port_number(args.port)
    with state_lock(directory), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if not (directory / "projects.json").exists():
            init(directory)
        option = socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else socket.SO_REUSEADDR
        listener.setsockopt(socket.SOL_SOCKET, option, 1)
        listener.bind((host, port))
        listener.listen(128)
        tunnel = (
            contextlib.nullcontext(external_tunnel)
            if external_tunnel is not None
            else _resolve_tunnel_context(run_mode, args, port)
        )
        with tunnel as (origin, cloudflared):
            nonce = secrets.token_urlsafe(24)
            secret_token = ensure_secret_url_token(directory) if auth_mode == "secret-url" else None
            mcp_path = f"/mcp/{secret_token}" if secret_token else "/mcp"
            service = server(
                directory, port, origin, host=host, power=args.enable_power,
                plugins=[] if args.no_plugins else args.plugin, nonce=nonce,
                auth_mode=auth_mode, secret_token=secret_token,
            )
            runtime = directory / "runtime.json"
            write_json(runtime, {
                "port": port, "origin": origin, "nonce": nonce,
                "authMode": auth_mode, "mcpPath": mcp_path, "pid": os.getpid(),
            })
            if on_ready is not None:
                on_ready(origin, service, mcp_path, auth_mode)
            if cloudflared:
                def watch():
                    cloudflared.wait()
                    service.should_exit = True

                threading.Thread(target=watch, daemon=True).start()
            if stop_event is not None:
                def watch_stop():
                    stop_event.wait()
                    service.should_exit = True

                threading.Thread(target=watch_stop, daemon=True).start()
            try:
                if host != "127.0.0.1":
                    print(f"Listening on: http://{host}:{port}{mcp_path}", flush=True)
                print(f"MCP endpoint: {origin}{mcp_path}", flush=True)
                service.run(sockets=[listener])
            finally:
                runtime.unlink(missing_ok=True)


def run_app(directory, args):
    """一体化托管模式：由桌面伴侣界面统一控制 serve/tunnel 启动、停止与授权模式。"""
    from .desktop_ui import ServiceController, SingleInstanceGuard, load_desktop_prefs, run_desktop_companion

    guard = SingleInstanceGuard(directory)
    if not guard.acquire():
        guard.signal_existing()
        return

    saved = load_desktop_prefs(directory)
    initial_config = {
        "mode": args.mode if args.mode is not None else saved["mode"],
        "authMode": args.auth if args.auth is not None else saved["authMode"],
        "origin": args.origin if args.origin is not None else saved["origin"],
        "tunnelToken": args.tunnel_token if args.tunnel_token is not None else saved["tunnelToken"],
        "port": args.port if args.port is not None else saved["port"],
        "noPlugins": bool(args.no_plugins),
        "plugins": list(args.plugin or []),
        "enablePower": bool(args.enable_power),
    }
    controller = ServiceController(directory, initial_config)
    if not args.no_autostart:
        controller.start(initial_config)
    try:
        run_desktop_companion(
            directory,
            controller=controller,
            use_tray=not args.no_tray,
            start_hidden=args.start_hidden,
            on_shutdown=controller.stop,
        )
    finally:
        controller.stop()
        guard.release()


def approve(directory, ticket):
    from .owner_auth import OwnerAuth

    runtime = read_json(directory / "runtime.json", {})
    if not runtime:
        raise ValueError("Start the service and open the connector approval page first.")
    auth = OwnerAuth(directory / "owner.sqlite3", runtime["origin"], "registered project permissions")
    if not auth.approve(ticket):
        raise ValueError("Invalid or expired owner approval code.")
    print("Approved. Return to the browser and select Continue.")


def terminate(_signal, _frame):
    # Uvicorn re-delivers handled signals after ASGI shutdown. Unwind the
    # outer lock, runtime metadata and tunnel cleanup on SIGTERM too.
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gemini-bridge")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    reply = commands.add_parser("reply", help="Send a local agent report to the dispatching chat")
    add_reply_arguments(reply)
    reply.add_argument("--state-dir", type=Path, help="State directory of the dispatching Bridge")
    commands.add_parser("init", help="Initialize local state")
    add = commands.add_parser("add", help="Register a trusted project directory")
    add.add_argument("path", type=Path)
    add.add_argument("--name")
    add.add_argument("--default", action="store_true")
    add.add_argument("--replace", action="store_true")
    add.add_argument("--tasks-file", type=Path)
    commands.add_parser("remove", help="Unregister a project").add_argument("name")
    commands.add_parser("projects", help="List registered projects")
    commands.add_parser("approve", help="Approve the OAuth link code shown in your browser").add_argument("code")
    install = commands.add_parser("install-host", help="Register the user-level browser native host")
    install.add_argument("--chrome-id", action="append", default=[], help="Chromium extension ID; repeat for multiple IDs")
    desktop = commands.add_parser("desktop", help="Launch the standalone desktop approval companion")
    desktop.add_argument("--no-tray", action="store_true", help="Close directly instead of minimizing to system tray")
    desktop.add_argument("--start-hidden", action="store_true", help="Start minimized in system tray")
    for name in ("serve", "tunnel", "app"):
        help_text = {
            "serve": "Serve MCP locally",
            "tunnel": "Serve MCP with Cloudflare HTTPS tunnel (temporary or named)",
            "app": "Start MCP service, HTTPS tunnel, and standalone desktop companion together",
        }[name]
        serve = commands.add_parser(name, help=help_text)
        serve.add_argument("--host", default="127.0.0.1", help="Bind address for local HTTP server (default: 127.0.0.1; use 0.0.0.0 for LAN/port-forwarding)")
        serve.add_argument("--port", type=int)
        selected = serve.add_mutually_exclusive_group()
        selected.add_argument("--no-plugins", action="store_true")
        selected.add_argument("--plugin", action="append", help="Enable only the named installed plugins")
        serve.add_argument("--enable-power", action="store_true", help="Enable the optional Linux logind tools")
        serve.add_argument("--origin", help="Public HTTPS origin for reverse proxy or Cloudflare Named Tunnel")
        serve.add_argument(
            "--auth",
            choices=("oauth", "secret-url", "none"),
            default=None if name == "app" else "oauth",
            help="Authentication mode: standard OAuth 2.1, 256-bit secret-url, or none (no auth on /mcp for custom port-forwarding/reverse-proxy)",
        )
        if name in ("tunnel", "app"):
            serve.add_argument("--tunnel-token", help="Cloudflare Named Tunnel token for a fixed HTTPS domain")
        if name == "app":
            serve.add_argument("--mode", choices=("tunnel", "serve"), default=None,
                               help="Run with Cloudflare tunnel or local/reverse-proxy serve mode (defaults to saved preference)")
            serve.add_argument("--no-autostart", action="store_true",
                               help="Open the desktop companion without auto-starting the MCP service")
            serve.add_argument("--no-tray", action="store_true", help="Close directly instead of minimizing to system tray")
            serve.add_argument("--start-hidden", action="store_true", help="Start minimized in system tray")
    argv = list(sys.argv[1:] if argv is None else argv)
    # Older installations issued 32-character base64url codes, including leading hyphens.
    if len(argv) == 2 and argv[0] == "approve" and re.fullmatch(r"-[A-Za-z0-9_-]{31}", argv[1]):
        argv.insert(1, "--")
    args = parser.parse_args(argv)
    directory = state_dir()
    os.umask(0o077)
    try:
        if args.command == "reply":
            from .control_store import Store
            from .native_host import health

            directory = args.state_dir or directory
            instance, _ = health(directory)
            path = directory / "control.sqlite3"
            if not instance or not path.is_file():
                raise ValueError("Cannot reach the local Bridge mailbox in this state directory.")
            receipt = submit_reply(Store(path, note_instance=instance), args)
            print(json.dumps(receipt, ensure_ascii=False))
        elif args.command == "projects":
            print(json.dumps(config(directory), indent=2, ensure_ascii=False))
        elif args.command == "approve":
            approve(directory, args.code)
        elif args.command == "install-host":
            from .install_host import install as register

            register(directory, args.chrome_id)
        elif args.command == "desktop":
            from .desktop_ui import run_desktop_companion

            run_desktop_companion(
                directory,
                use_tray=not args.no_tray,
                start_hidden=args.start_hidden,
            )
        elif args.command == "app":
            prior = signal.signal(signal.SIGTERM, terminate)
            try:
                run_app(directory, args)
            finally:
                signal.signal(signal.SIGTERM, prior)
        elif args.command in ("serve", "tunnel"):
            prior = signal.signal(signal.SIGTERM, terminate)
            try:
                run(directory, args)
            finally:
                signal.signal(signal.SIGTERM, prior)
        else:
            with state_lock(directory):
                if args.command == "init":
                    init(directory)
                else:
                    edit_projects(directory, args)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"gemini-bridge: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130)


if __name__ == "__main__":
    main()
