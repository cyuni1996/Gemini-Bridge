"""Resolve validated MCP arguments against the owner's registry before touching tool data."""

import hashlib
import json
import os
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .project_edit import Edit, make_edit, read_text, unified
from .project_registry import git

PROJECT_TOOLS = {
    "file_access_scope",
    "read_lines",
    "read_project_files",
    "apply_patch",
    "search_files",
    "inspect_audio",
    "delete_file",
    "run_task",
}
FILES = {
    "list_directory": "read",
    "read_file": "read",
    "read_image": "read",
    "write_file": "write",
    "write_files": "write",
    "create_directory": "write",
    "create_upload_url": "write",
    "create_download_url": "read",
    "create_download_urls": "read",
}
POWER = {"shutdown_pc", "suspend_pc", "power_status", "cancel_power_request"}


@dataclass
class Scope:
    project: str
    permissions: tuple
    targets: list
    impact: str
    command_prefix: str | None = None

    def summary(self):
        paths = ", ".join(self.targets)
        return f"{self.impact} · {paths}"[:2000]

    def mode(self, policy):
        modes = [
            policy.get("tasks", {}).get(p[5:], "deny")
            if p.startswith("task:")
            else policy.get("plugins", {}).get(p[7:], "deny")
            if p.startswith("plugin:")
            else policy.get(p, "deny")
            for p in self.permissions
        ]
        if "command" in self.permissions:
            command_mode = policy.get("command", "ask")
            if (command_mode == "ask" and self.command_prefix is not None
                and self.command_prefix in policy.get("commandAllowPrefixes", [])):
                command_mode = "allow"
            modes[self.permissions.index("command")] = command_mode
        return "deny" if "deny" in modes else "ask" if "ask" in modes else "allow"


def file_stamp(path):
    try:
        s = path.stat()
    except FileNotFoundError:
        return None
    return [s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def tree_stamp(folder):
    h = hashlib.sha256()

    def fail(exc):
        raise exc

    for base, dirs, names in os.walk(folder, onerror=fail):
        if os.name == "nt":
            dirs[:] = [d for d in dirs if not (Path(base) / d).lstat().st_file_attributes & 0x400]
        dirs.sort()
        for name in sorted(dirs + names):
            p = Path(base) / name
            s = p.lstat()
            h.update(os.fsencode(p))
            h.update(str((s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)).encode())
    return h.hexdigest()


def preview(action, args, scope):
    paths = [Path(p) for p in scope.targets]
    signature = [[str(p), file_stamp(p)] for p in paths]
    for p, entry in zip(paths, signature):
        if p.is_dir() and action not in POWER and action != "run_command":
            entry.append(tree_stamp(p))
            if action.startswith("git_") and (p / ".git").is_file():
                for key in ("HEAD", "index", "config", "packed-refs", "refs"):
                    meta = Path(
                        os.fsdecode(
                            git(p, "rev-parse", "--path-format=absolute", "--git-path", key)
                        ).strip()
                    )
                    entry.append(tree_stamp(meta) if meta.is_dir() else file_stamp(meta))
    diff = None
    if action == "apply_patch":
        sha, before = read_text(paths[0])
        if sha != args["expected_sha256"]:
            raise ValueError(f"Stale sha256. Current sha256={sha}; read the file again.")
        diff = unified(before, make_edit(before, [Edit(**e) for e in args["edits"]]), str(paths[0]))
    elif action == "write_file" and args["encoding"] == "utf8":
        if len(args["content"]) <= 96000 and (
            not paths[0].exists() or (paths[0].is_file() and paths[0].stat().st_size <= 96000)
        ):
            try:
                before = read_text(paths[0])[1] if paths[0].exists() else ""
                diff = unified(before, args["content"], str(paths[0]))
            except (UnicodeError, ValueError):
                pass
    elif action == "write_files":
        parts = []
        for item, target in zip(args["files"], paths):
            if item.get("encoding", "utf8") != "utf8" or len(item["content"]) > 48000:
                continue
            if target.exists() and (not target.is_file() or target.stat().st_size > 48000):
                continue
            try:
                before = read_text(target)[1] if target.exists() else ""
                chunk = unified(before, item["content"], str(target))
                if chunk:
                    parts.append(chunk)
            except (UnicodeError, ValueError):
                pass
            if sum(len(x) for x in parts) > 1800:
                break
        if parts:
            diff = "\n".join(parts)
    if diff and len(diff) > 1800:
        diff = diff[:1770] + "\n…（差异已截断）"
    return signature, diff


def scoped_git(a, checkout, projects):
    args = a["args"]
    paths = [checkout]
    flags, names = args, []
    if "--" in args:
        split = args.index("--")
        flags, names = args[:split], args[split + 1 :]
        for name in names:
            if not name or name[0] == ":" or any(c in name for c in "*?[") or ".." in Path(name).parts:
                raise ValueError("Use explicit project file paths after --.")
            paths.append(projects.path(checkout, name))

    def ref(value):
        return (
            bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*(?:[~^][0-9]*)?", value))
            and ".." not in value
        )

    if "action" in a:
        action = a["action"]
        allowed = {
            "--short",
            "--branch",
            "--porcelain",
            "--porcelain=v1",
            "--stat",
            "--name-only",
            "--name-status",
            "--cached",
            "--staged",
            "--oneline",
            "--decorate",
            "--all",
            "--graph",
            "--abbrev-ref",
            "--show-toplevel",
            "--verify",
            "-n",
            "--no-patch",
        }
        if flags and (
            action in {"branches", "remotes", "tags", "stash_list"}
            or not all(x in allowed or re.fullmatch(r"-[1-9][0-9]{0,2}", x) or ref(x) for x in flags)
        ):
            raise PermissionError("Unsupported scoped Git inspection arguments.")
        return ("read",), paths

    sub = a["subcommand"]
    if sub in ("push", "fetch", "pull") and args == flags:
        # A remote name is owner configuration. Never interpret a caller-supplied URL or path as a remote.
        remotes = os.fsdecode(git(checkout, "remote")).splitlines()
        delete = sub == "push" and "--delete" in args
        parts = [x for x in args if x != "--delete"] if delete else args
        if parts and (parts[0] not in remotes or not re.fullmatch(r"[A-Za-z0-9_][\w.-]*", parts[0])):
            raise PermissionError("Select a remote already configured in this checkout.")
        if len(parts) > 2 or (len(parts) == 2 and not ref(parts[1])) or (delete and len(parts) != 2):
            raise PermissionError("Select a configured remote and a single branch.")
        if sub == "push":
            return (("push", "delete") if delete else ("push",)), paths
        return (("write", "delete") if sub == "pull" else ("write",)), paths
    if sub == "commit" and len(args) == 2 and args[0] == "-m":
        return ("write",), paths
    if sub in ("add", "rm", "restore") and not flags and names:
        return (("delete",) if sub == "rm" else ("write",)), paths
    if sub == "init" and not args:
        return ("write",), paths
    if sub in ("tag", "branch") and len(args) in (1, 2) and all(ref(x) for x in args):
        return ("write",), paths
    if sub in ("tag", "branch") and len(args) == 2 and args[0] in ("-d", "-D") and ref(args[1]):
        return ("delete",), paths
    if (
        sub in ("checkout", "switch", "merge", "rebase", "cherry-pick", "reset")
        and len(args) == 1
        and ref(args[0])
    ):
        return ("write", "delete"), paths
    raise PermissionError("These Git arguments have no project-scoped permission.")


class Resolver:
    def __init__(self, projects, store, plugin_tools):
        self.projects, self.store, self.plugin_tools = projects, store, plugin_tools

    def project_roots(self, checkouts):
        result = {}
        for project, spec in self.projects.config["projects"].items():
            root = self.projects.guard(spec["root"])
            roots = {root}
            if root.is_dir() and (root / ".git").exists():
                roots.update(checkouts(root))
            result[project] = roots
        return result

    def owner(self, path, project_roots=None):
        if project_roots is None:
            project_roots = self.project_roots(self.projects.checkouts)
        matches = set()
        for project, roots in project_roots.items():
            for checkout in roots:
                if path.is_relative_to(checkout):
                    self.projects.path(checkout, str(path))
                    matches.add(project)
                elif checkout.is_relative_to(path) and not any(path.is_relative_to(r) for r in roots):
                    raise PermissionError("Target contains a registered checkout.")
        if len(matches) != 1:
            raise PermissionError("Target must belong to one registered project.")
        return matches.pop()

    def handle(self, cid, kind, key):
        with self.store.tx() as db:
            row = db.execute(
                "SELECT * FROM handles WHERE id=? AND kind=? AND cid=?", (key, kind, cid)
            ).fetchone()
        if not row:
            raise PermissionError("Unknown handle for this connection.")
        return row

    def resolve(self, cid, action, a):
        if action in self.plugin_tools:
            return self.plugin_tools[action].resolve(self, cid, action, a)
        # This cache belongs to one resolution. The execution recheck calls resolve again.
        checkouts = cache(self.projects.checkouts)
        project_roots = None
        project = None
        rights = ("read",)
        detail = ""
        if action in PROJECT_TOOLS:
            if a.get("project") and a["project"] not in self.projects.config["projects"]:
                raise PermissionError("Unknown or unavailable project.")
            project, spec, checkout = self.projects.select(
                a.get("project"), a.get("worktree"), checkouts=checkouts
            )
            if action == "read_project_files":
                values = [f["path"] for f in a["files"]]
            else:
                values = [a.get("path", a.get("under", "."))]
            paths = [self.projects.path(checkout, v) for v in values]
            if action == "run_task":
                if a["task"] not in spec["tasks"]:
                    raise PermissionError("Unregistered project task.")
                rights = ("task:" + a["task"],)
                detail = " ".join(spec["tasks"][a["task"]]["argv"])
            elif action == "apply_patch":
                rights = ("read",) if a["dry_run"] else ("read", "write")
            elif action == "delete_file":
                rights = ("read",) if a["mode"] == "preview" else ("delete",)
                detail = a["mode"]
        elif action in FILES or action == "move_file":
            values = (
                [f["path"] for f in a["files"]]
                if action == "write_files"
                else a["paths"]
                if action == "create_download_urls"
                else ([a["source"], a["destination"]] if action == "move_file" else [a["path"]])
            )
            if a.get("project") is not None or a.get("worktree") is not None:
                if a.get("project") and a["project"] not in self.projects.config["projects"]:
                    raise PermissionError("Unknown or unavailable project.")
                project, _, checkout = self.projects.select(
                    a.get("project"), a.get("worktree"), checkouts=checkouts
                )
                paths = [self.projects.path(checkout, v) for v in values]
            else:
                paths = [self.projects.file_path(v) for v in values]
            rights = ("write", "delete") if action == "move_file" else (FILES[action],)
            detail = {
                "create_upload_url": f"签发一次上传链接；允许覆盖={a.get('overwrite', False)}，内容由上传方提供。",
                "create_download_url": "签发一次下载链接。",
                "create_download_urls": "为每个目标签发一次下载链接。",
            }.get(action, "")
            if action == "write_file":
                detail = f"写入 {len(a['content'])} 个{a['encoding']}字符，允许覆盖={a['overwrite']}。"
            elif action == "write_files":
                total_chars = sum(len(f["content"]) for f in a["files"])
                detail = f"批量写入 {len(a['files'])} 个文件（共 {total_chars} 字符）。"
        elif action in ("git_read", "git_exec"):
            checkout = self.projects.file_path(a["repo_path"])
            project_roots = self.project_roots(checkouts)
            project = self.owner(checkout, project_roots)
            self.projects.select(project, str(checkout), checkouts=checkouts)
            rights, paths = scoped_git(a, checkout, self.projects)
            detail = json.dumps([a.get("action", a.get("subcommand")), *a["args"]], ensure_ascii=False)
        elif action in ("task_status", "cancel_task"):
            row = self.handle(cid, "task", a["job_id"])
            project, rights, paths = row["project"], (row["permission"],), [Path(row["target"])]
            detail = a["job_id"]
        elif action in POWER:
            project, _, checkout = self.projects.select(a.get("project"))
            paths, rights = [checkout], ("power",)
            detail = {
                "shutdown_pc": "将在 60 秒倒计时结束时关闭整台电脑。",
                "suspend_pc": "将在 60 秒倒计时结束时挂起整台电脑。",
                "cancel_power_request": "取消本连接的电源倒计时。",
                "power_status": "查看本连接的电源请求和整机可用状态。",
            }[action]
        else:
            raise PermissionError("No project-scoped grant is defined for this tool.")
        if project_roots is None:
            project_roots = self.project_roots(checkouts)
        return self.target_scope(project, rights, paths, action, detail, project_roots=project_roots)

    def target_scope(self, project, rights, paths, action, detail="", *, project_roots=None):
        if project_roots is None:
            project_roots = self.project_roots(self.projects.checkouts)
        owners = {self.owner(p, project_roots) for p in paths}
        if len(owners) != 1 or (project and project not in owners):
            raise PermissionError("All targets must belong to the same project.")
        return Scope(
            owners.pop(), rights, [str(p) for p in paths], (action + " " + detail).strip()[:1800]
        )
