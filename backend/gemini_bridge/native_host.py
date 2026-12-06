"""Owner-only Native Messaging v1 control plane."""

import http.client
import json
import os
import signal
import sqlite3
import struct
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .control_store import Problem, Store
from .settings import read_json, state_dir

from .workspace_admin import WorkspaceError, native_add, native_workspace_request
from .path_reveal import RevealError, desktop_available, show_target

MAX_REQUEST = 8192
MAX_REPLY = 1024 * 1024 - 1


def health(directory):
    runtime = read_json(directory / "runtime.json", {})
    if not runtime:
        return None, {}
    connection = http.client.HTTPConnection("127.0.0.1", runtime["port"], timeout=1.25)
    try:
        connection.request("GET", "/healthz", headers={"X-Gemini-Bridge-Check": runtime["nonce"]})
        reply = connection.getresponse()
        if (reply.status == 200 and reply.read(16) == b"ready\n"
            and reply.getheader("X-Gemini-Bridge-Enforcement") == "v1"
            and reply.getheader("X-Gemini-Bridge-Catalog") == runtime["origin"]):
            origin = runtime["origin"]
            mcp_path = runtime.get("mcpPath") or "/mcp"
            return origin, {
                "port": runtime["port"],
                "version": __version__,
                "origin": origin,
                "authMode": runtime.get("authMode") or "oauth",
                "mcpPath": mcp_path,
                "mcpUrl": f"{origin}{mcp_path}",
                "pid": runtime.get("pid"),
            }
    except (OSError, http.client.HTTPException):
        pass
    finally:
        connection.close()
    return None, {}



def _service_log_tail(directory: Path, max_chars: int = 800) -> str:
    log_path = directory / "service.log"
    if not log_path.is_file():
        return ""
    try:
        raw = log_path.read_bytes()[-4096:]
        return raw.decode("utf-8", errors="replace").strip()[-max_chars:]
    except OSError:
        return ""


def _find_listening_pid_windows(port: int) -> int | None:
    if os.name != "nt" or not port:
        return None
    try:
        res = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, text=True, timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        needle = f"127.0.0.1:{port}"
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1] == needle and parts[3].upper() == "LISTENING":
                pid = int(parts[4])
                if pid > 0 and pid != os.getpid():
                    return pid
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _start_local_service(directory: Path, request: dict) -> dict:
    instance, svc = health(directory)
    if instance:
        return {"started": False, "alreadyRunning": True, "service": {"state": "ready", **svc}}
    mode = str(request.get("mode") or "tunnel").strip().lower()
    if mode not in {"tunnel", "serve"}:
        raise ValueError("Invalid service mode.")
    auth_mode = str(request.get("authMode") or "secret-url").strip().lower()
    if auth_mode not in {"secret-url", "oauth"}:
        raise ValueError("Invalid auth mode.")
    cmd = [sys.executable, "-m", "gemini_bridge.cli", mode, "--auth", auth_mode]
    origin = str(request.get("origin") or "").strip()
    if origin:
        cmd.extend(["--origin", origin])
    token = str(request.get("tunnelToken") or "").strip()
    if token and mode == "tunnel":
        cmd.extend(["--tunnel-token", token])
    port = request.get("port")
    if port not in (None, ""):
        port_int = int(port)
        if not 1024 <= port_int <= 65535:
            raise ValueError("Port must be between 1024 and 65535.")
        cmd.extend(["--port", str(port_int)])

    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / "service.log"
    env = os.environ.copy()
    env["GEMINI_BRIDGE_STATE_DIR"] = str(directory)
    env["PYTHONUTF8"] = "1"
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    with log_path.open("wb") as log_file:
        proc = subprocess.Popen(cmd, stdout=log_file, **kwargs)
    pid_file = directory / "service.pid"
    pid_file.write_text(
        json.dumps({"pid": proc.pid, "mode": mode, "authMode": auth_mode}, ensure_ascii=False),
        encoding="utf-8",
    )
    return {"started": True, "pid": proc.pid, "mode": mode, "authMode": auth_mode}


def _stop_local_service(directory: Path) -> dict:
    pids = []
    runtime = read_json(directory / "runtime.json", {})
    pid_meta = read_json(directory / "service.pid", {})
    for candidate in (runtime.get("pid"), pid_meta.get("pid")):
        if isinstance(candidate, int) and candidate > 0 and candidate != os.getpid() and candidate not in pids:
            pids.append(candidate)
    if not pids and isinstance(runtime.get("port"), int):
        found = _find_listening_pid_windows(runtime["port"])
        if found:
            pids.append(found)
    killed = []
    for pid in pids:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True, timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                os.kill(pid, signal.SIGTERM)
            killed.append(pid)
        except (OSError, subprocess.SubprocessError):
            pass
    (directory / "runtime.json").unlink(missing_ok=True)
    (directory / "service.pid").unlink(missing_ok=True)
    return {"stopped": True, "pids": killed}


def dashboard(directory, store, instance, service):
    projects, registry, plugins = [], "ready", []
    capabilities = {}
    try:
        data = (
            store.catalog(instance) if store else read_json(directory / "projects.json", {"projects": {}, "default": None})
        )
        capabilities = dict(data.get("capabilities", {}), workspaceAdd=bool(data.get("workspaceEndpoint")),
                            pathReveal=bool(data.get("revealSupported")) and desktop_available()) if store else {}
        plugins = data.get("plugins", []) if store else []
        for name, p in list(data["projects"].items())[:64]:
            projects.append(
                {
                    "id": name,
                    "path": p["root"],
                    "tasks": list(p["tasks"])[:32],
                    "isDefault": name == data.get("default"),
                }
            )
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        projects, registry = [], "unavailable"
    capabilities["serviceControl"] = True
    if store:
        capabilities["ownerNoteScopes"] = True
    summary = store.dashboard(instance) if store else {
        "connections": [], "policies": [], "pendingCount": 0, "activeCalls": [], "lastToolCall": None,
    }
    if capabilities.get("command"):
        for row in summary["policies"]:
            row["policy"].setdefault("command", "ask")
            row["policy"].setdefault("commandAllowPrefixes", [])
    return {
        "service": {
            "state": "ready" if instance else "offline",
            **service,
            "logTail": "" if instance else _service_log_tail(directory),
        },
        "projects": projects,
        "registry": registry,
        "enforcement": "active" if store else "not_installed",
        "mode": "local",
        "plugins": plugins,
        "capabilities": capabilities,
        "ownerNotes": store.list_notes(10) if store else [],
        "chatSessions": store.list_chat_sessions(instance) if store else [],
        **summary,
    }


def dispatch(request, directory=None):
    if not isinstance(request, dict) or type(request.get("v")) is not int or request["v"] != 1:
        return error("version", "Unsupported native protocol version.")
    fields = {
        "dashboard.get": set(),
        "projects.add": {"path"},
        "path.reveal": {"path"},
        "policy.save": {"projectId", "policy", "revision"},
        "approvals.list": set(),
        "approvals.decide": {"id", "decision"},
        "activity.list": {"cursor"},
        "calls.stop": {"id"},
        "notes.enqueue": {"text"},
        "notes.cancel": {"id"},
        "session.ticket": {"cid", "path"},
        "session.mode": {"cid", "path", "mode"},
        "service.start": set(),
        "service.stop": set(),
        "service.restart": set(),
    }
    op = request.get("op")
    if not isinstance(op, str) or op not in fields:
        return error("unsupported", "Unknown native operation.")
    if op == "path.reveal" and "projectId" in request:
        fields[op].add("projectId")
    if op == "projects.add":
        fields[op] |= set(request) & {"name", "makeDefault"}
    if op == "notes.enqueue":
        fields[op] |= set(request) & {"mode", "cid", "from", "scope", "sessionPath"}
    if op == "session.ticket":
        fields[op] |= set(request) & {"draftToken", "lookupOnly"}
    if op == "approvals.list" and "cursor" in request:
        fields[op] = {"cursor"}
    if op in {"service.start", "service.restart"}:
        fields[op] |= set(request) & {"mode", "authMode", "origin", "tunnelToken", "port"}
    if request.keys() != fields[op] | {"v", "op"}:
        return error("invalid_request", "Unexpected or missing native message fields.")
    try:
        directory = directory if directory is not None else state_dir()
        instance, service = health(directory)
        path = directory / "control.sqlite3"
        store = Store(path, note_instance=instance) if instance and path.is_file() else None
        if op == "dashboard.get":
            data = dashboard(directory, store, instance, service)
        elif op == "service.start":
            data = _start_local_service(directory, request)
        elif op == "service.stop":
            data = _stop_local_service(directory)
        elif op == "service.restart":
            _stop_local_service(directory)
            time.sleep(0.4)
            data = _start_local_service(directory, request)
        elif not store:
            return error("unavailable", "本机权限服务未就绪。")
        elif op == "session.ticket":
            if not store.catalog(instance).get("capabilities", {}).get("sessionTickets"):
                return error("unavailable", "请先更新正在运行的本机助手。")
            lookup = request.get("lookupOnly", False)
            if type(lookup) is not bool:
                return error("invalid_request", "无效的查询参数。")
            data = store.chat_ticket(instance, request["cid"], request["path"], request.get("draftToken"),
                                     lookup_only=lookup)
        elif op == "session.mode":
            if not store.catalog(instance).get("capabilities", {}).get("sessionModes"):
                return error("unavailable", "请先更新正在运行的本机助手。")
            data = store.set_chat_mode(instance, request["cid"], request["path"], request["mode"])
        elif op == "notes.enqueue":
            data = {"note": store.enqueue_note(request["text"], cid=request.get("cid", "*"),
                                               mode=request.get("mode", "note"), sender=request.get("from", "owner"),
                                               session_path=request.get("sessionPath"), scope=request.get("scope"))}
        elif op == "notes.cancel":
            if not isinstance(request["id"], str):
                return error("invalid_request", "Expected a note ID.")
            data = {"note": store.cancel_note(request["id"])}
        elif op == "path.reveal":
            catalog = store.catalog(instance)
            if not catalog.get("revealSupported"):
                return error("unavailable", "请更新并启动本机助手。")
            target = native_workspace_request(catalog, {"op": op, "path": request["path"],
                                                        "projectId": request.get("projectId")})
            data = show_target(target)
        elif op == "projects.add":
            data = native_add(store.catalog(instance), request)
        elif op == "policy.save":
            catalog = store.catalog(instance)
            data = store.save(
                request["projectId"], request["policy"], request["revision"], catalog["projects"],
                {item["permissionKey"] for item in catalog.get("plugins", [])},
                commands=bool(catalog.get("capabilities", {}).get("command")),
            )
        elif op == "calls.stop":
            data = store.stop_call(instance, request["id"])
        elif op == "approvals.list":
            data = store.approvals(request.get("cursor"))
        elif op == "approvals.decide":
            data = store.decide(request["id"], request["decision"], instance=instance)
        else:
            data = store.activity(request["cursor"])
        return {"v": 1, "ok": True, "data": data}
    except (Problem, WorkspaceError, RevealError) as exc:
        return error(exc.code, str(exc))
    except (TypeError, ValueError, KeyError, RecursionError):
        return error("invalid_request", "Invalid control data.")
    except (OSError, sqlite3.Error):
        return error("unavailable", "无法访问本机权限数据。")


def error(code, message):
    return {"v": 1, "ok": False, "error": {"code": code, "message": message}}


def send(out, reply):
    payload = json.dumps(reply, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_REPLY:
        payload = json.dumps(error("too_large", "Dashboard payload exceeded its limit.")).encode()
    out.write(struct.pack("=I", len(payload)) + payload)
    out.flush()


def serve_frames(source, out):
    while header := source.read(4):
        if len(header) != 4:
            return
        length = struct.unpack("=I", header)[0]
        if not 0 < length <= MAX_REQUEST:
            send(out, error("bad_length", "Invalid native message size."))
            return
        message = source.read(length)
        if len(message) != length:
            return
        try:
            request = json.loads(message)
        except (ValueError, RecursionError):
            send(out, error("invalid_json", "Expected a JSON object."))
            continue
        send(out, dispatch(request))


def main():
    if sys.platform == "win32":
        import msvcrt
        import os
        for stream in (sys.stdin, sys.stdout):
            msvcrt.setmode(stream.fileno(), os.O_BINARY)
    serve_frames(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
