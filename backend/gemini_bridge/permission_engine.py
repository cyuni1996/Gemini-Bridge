"""MCP authorization and single-use execution. Owner decisions are local Native Messaging only."""

import asyncio
import contextlib
import contextvars
import json
import logging
import time
from pathlib import Path

from mcp import types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP

from .agent_cli_adapters import approval_notice, prepare_dispatch, reply_session
from .control_store import Problem, Store
from .files import before_publish, path_bindings
from .permission_scope import Resolver, Scope, file_stamp, preview

active_call = contextvars.ContextVar("bridge_authorized_call")
logger = logging.getLogger(__name__)
executing_job = contextvars.ContextVar("bridge_executing_job", default=None)
secret_url_subject = contextvars.ContextVar("bridge_secret_url_subject", default=None)


def _inline_schema_refs(schema: dict) -> dict:
    """Resolve local #/$defs references inline so MCP clients that strip $defs still see item schemas."""
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return schema

    def resolve(node, seen=()):
        if isinstance(node, list):
            return [resolve(item, seen) for item in node]
        if not isinstance(node, dict):
            return node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref[len("#/$defs/"):]
            if name in defs and name not in seen:
                merged = {**defs[name], **{k: v for k, v in node.items() if k != "$ref"}}
                return resolve(merged, (*seen, name))
        return {k: resolve(v, seen) for k, v in node.items() if k != "$defs"}

    return resolve(schema)


class ProtectedMCP(FastMCP):
    async def list_tools(self):
        tools = await super().list_tools()
        receipt = {
            "type": "object",
            "required": ["id", "status", "next"],
            "properties": {
                "id": {"type": "string"},
                "status": {"const": "pending"},
                "next": {"type": "string"},
            },
        }
        messages = {"type": "array", "items": {"type": "object", "properties": {
            "from": {"type": "string", "description": "留言来源署名，如 owner 或 codex。"},
        }}}
        interrupted = {
            "type": "object", "required": ["interrupted_by_owner", "_owner_messages"],
            "properties": {"interrupted_by_owner": {"const": True}, "_owner_messages": messages},
        }
        for tool in tools:
            inlined = _inline_schema_refs(tool.inputSchema)
            tool.inputSchema = {**inlined, "properties": {
                **inlined.get("properties", {}),
                "session_token": {"type": "string", "description": "本聊天的 Gemini Bridge 会话凭证（启用会话凭证后必填）。"},
            }}
            if tool.outputSchema:
                original = dict(tool.outputSchema)
                definitions = original.pop("$defs", None)
                original["properties"] = {**original.get("properties", {}), "_owner_messages": messages}
                variants = [original, interrupted]
                if tool.name not in ("approval_status", "cancel_approval"):
                    variants.append(receipt)
                tool.outputSchema = {"type": "object", "anyOf": variants}
                if definitions is not None:
                    tool.outputSchema["$defs"] = definitions
        return tools

    async def call_tool(self, name, arguments):
        token = get_access_token()
        subject = token.subject if token else secret_url_subject.get()
        if not subject:
            raise PermissionError("An authenticated connection is required.")
        if name == "run_command" and (cancellation := getattr(self, "command_cancellation", None)):
            request_id = self._mcp_server.request_context.request_id
            return await cancellation.track(
                subject, request_id, lambda: self.permissions.call(subject, name, arguments)
            )
        return await self.permissions.call(subject, name, arguments)


class Permissions:
    def __init__(self, mcp, projects, auth, path, plugins):
        self.mcp, self.projects, self.auth = mcp, projects, auth
        self.instance = auth.issuer
        self.store = Store(path, note_instance=self.instance)
        self.plugins = plugins
        self.resolver = Resolver(projects, self.store, plugins.tools)
        auth.ticket_binding = self.ticket_binding
        mcp.permissions = self
        self.local_jobs = {}
        self.background_jobs = set()
        self.links = None
        self.sync_links()
        self.store.register_catalog(self.instance, dict(projects.config, plugins=plugins.metadata, capabilities=plugins.capabilities), self.links)

        @mcp.tool(annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
        def approval_status(id: str) -> dict:
            """Query your one-time request by ID. A succeeded request includes its result."""
            raise RuntimeError("Requires an authenticated connection.")

        @mcp.tool()
        def cancel_approval(id: str) -> dict:
            """Cancel your pending request before the owner decides it."""
            raise RuntimeError("Requires an authenticated connection.")

    @staticmethod
    def current_call():
        return active_call.get()

    def prepare_command(self, cid, command):
        directory = str(Path(self.store.path).resolve().parent)
        return prepare_dispatch(self.store, cid, command, ["gemini-bridge", "reply", "--state-dir", directory],
                                {"GEMINI_BRIDGE_STATE_DIR": directory})

    def sync_links(self):
        links = self.auth.connections()
        if links != self.links:
            self.store.sync_links(self.instance, links)
            self.links = links

    def identity(self, cid):
        self.sync_links()
        if cid not in self.links:
            raise PermissionError("Connection expired or revoked. Reconnect Gemini Bridge.")

    def power_grant(self):
        cid, scope, revision = active_call.get()

        def still_allowed():
            if cid not in self.auth.connections():
                return False
            with self.store.tx() as db:
                current, policy = self.store.policy(db, cid, scope.project)
            return revision == current and scope.mode(policy) != "deny"

        return (cid, scope.project), still_allowed

    def target_allowed(self, path, scope):
        return str(path) in scope.targets or self.plugins.allows_download(Path(path), scope.permissions)

    def ticket_binding(self, path):
        cid, scope, revision = active_call.get()
        if not self.target_allowed(path, scope):
            raise PermissionError("Transfer target changed.")
        return {
            "cid": cid,
            "project": scope.project,
            "rights": scope.permissions,
            "revision": revision,
            "stamp": file_stamp(Path(path)),
        }

    def verify_ticket(self, info):
        b = info.get("binding")
        if not b or b["cid"] not in self.auth.connections():
            raise PermissionError("Transfer grant expired.")
        with self.store.tx() as db:
            revision, policy = self.store.policy(db, b["cid"], b["project"])
        path = Path(info["path"])
        generated = self.plugins.allows_download(path, b["rights"])
        if not generated and self.resolver.owner(path) != b["project"]:
            raise PermissionError("Transfer project changed.")
        if (
            path.resolve() != path
            or file_stamp(path) != b["stamp"]
            or revision != b["revision"]
            or Scope(b["project"], b["rights"], [], "").mode(policy) == "deny"
        ):
            raise PermissionError("Transfer target or permission changed.")

    @staticmethod
    def effective_mode(project_mode, scope, session_mode):
        if project_mode == "deny":
            return "deny", None
        if not session_mode or session_mode == "inherit":
            return project_mode, None
        if session_mode == "disabled":
            return "deny", "当前会话已暂停使用本机工具，请在 Gemini Bridge 中重新开启。"
        is_read_only = scope.permissions == ("read",)
        if session_mode == "readonly":
            if is_read_only:
                return project_mode, None
            return "deny", "当前会话已设为仅只读，禁止写入、删除或执行命令。"
        if session_mode == "ask":
            if not is_read_only and project_mode == "allow":
                return "ask", None
            return project_mode, None
        return project_mode, None

    async def call(self, cid, name, arguments):
        self.identity(cid)
        arguments = dict(arguments or {})
        session = self.store.check_chat_ticket(cid, arguments.pop("session_token", None))
        with self.projects.snapshot():
            try:
                return await self._snapshot_call(cid, name, arguments, session=session)
            except Exception as exc:
                notes = self.store.claim_pending_notes(cid, name, session["token"] if session else None)
                if not notes:
                    raise
                result = types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=str(exc))])
                return self.attach_notes(result, notes)

    @staticmethod
    def attach_notes(result, notes, raw=None):
        if not notes:
            return result
        extra = {"_owner_messages": notes}
        if isinstance(result, dict):
            return {**result, **extra}
        # FastMCP serializes an untyped dict as a text block and omits structuredContent.
        if isinstance(raw, dict):
            data = dict(raw if result.structuredContent is None else result.structuredContent)
            data.update(extra)
            result.structuredContent = data
            result.content = [types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]
        else:
            if result.structuredContent is not None:
                result.structuredContent.update(extra)
            result.content.append(types.TextContent(type="text", text=json.dumps(extra, ensure_ascii=False)))
        return result

    def owner_interruption(self, db, cid, tool, scope, session, *, deferred=False):
        if scope.permissions == ("read",):
            return None
        if "write" not in scope.permissions and tool.annotations and tool.annotations.readOnlyHint:
            return None
        now = time.time()
        if not self.store.pending_steer(db, cid, now, session["token"] if session else None):
            return None
        data = {"interrupted_by_owner": True}
        # The approval worker has no MCP response. Leave notes queued for the next caller.
        if not deferred:
            data["_owner_messages"] = self.store.claim_notes(db, cid, tool.name, now, session["token"] if session else None)
        return types.CallToolResult(structuredContent=data, content=[
            types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))
        ])

    async def _snapshot_call(self, cid, name, arguments, *, session=None):
        tool = self.mcp._tool_manager.get_tool(name)
        if not tool:
            raise ValueError("Unknown tool.")
        metadata = tool.fn_metadata
        a = metadata.arg_model.model_validate(metadata.pre_parse_json(arguments)).model_dump(
            mode="json", by_alias=True
        )
        if name == "approval_status":
            result = self.status(cid, a["id"])
            return self.attach_notes(result, self.store.claim_pending_notes(cid, name, session["token"] if session else None))
        if name == "cancel_approval":
            row = self.store.decide(a["id"], "cancel", cid)
            result = {"id": row["id"], "status": row["status"]}
            return self.attach_notes(result, self.store.claim_pending_notes(cid, name, session["token"] if session else None))
        try:
            scope = self.resolver.resolve(cid, name, a)
        except (OSError, ValueError) as exc:
            with self.store.tx() as db:
                self.store.event(
                    db,
                    None,
                    cid,
                    a.get("project"),
                    name,
                    "denied",
                    "操作的范围或参数未通过检查。",
                    str(exc)[:800],
                )
            raise
        with self.store.tx() as db:
            revision, policy = self.store.policy(db, cid, scope.project)
            cur_sess = self.store.get_chat_session(db, cid, session["token"]) if session else None
            if session and cur_sess is None:
                raise PermissionError("会话凭证已失效，请重新填入凭证。")
            session = cur_sess
            mode, session_deny_reason = self.effective_mode(
                scope.mode(policy), scope, session["mode"] if session else None
            )
            if mode == "deny":
                self.store.event(db, None, cid, scope.project, name, "denied", session_deny_reason or self._activity_summary(name, a, scope))
        if mode == "deny":
            raise PermissionError(session_deny_reason or "Connection lacks permission for this project action.")
        if mode == "ask":
            if len(json.dumps(a)) > 4 * 1024 * 1024:
                raise ValueError("Operation is too large for the approval queue; use a transfer link.")
            signature, diff = await asyncio.to_thread(preview, name, a, scope)
            with self.store.tx() as db:
                if self.store.policy(db, cid, scope.project)[0] != revision:
                    raise PermissionError("Policy changed. Submit a fresh request.")
                if session:
                    fresh_sess = self.store.get_chat_session(db, cid, session["token"])
                    if not fresh_sess or fresh_sess["revision"] != session["revision"]:
                        raise PermissionError("会话权限已变更，请重新发起请求。")
                if interrupted := self.owner_interruption(db, cid, tool, scope, session):
                    return interrupted
                snap_payload = {"signature": signature, "permissions": scope.permissions}
                if session:
                    snap_payload["session"] = {"token": session["token"], "revision": session["revision"]}
                    if name == "run_command":
                        snap_payload["replyNotice"] = approval_notice(a["command"])
                aid = self.store.enqueue(
                    db,
                    self.instance,
                    cid,
                    scope.project,
                    name,
                    scope.targets,
                    scope.impact,
                    diff,
                    a,
                    snap_payload,
                    revision,
                )
                notes = self.store.claim_notes(db, cid, name, time.time(), session["token"] if session else None)
            receipt = {"id": aid, "status": "pending", "next": "Call approval_status with this id."}
            if notes:
                receipt["_owner_messages"] = notes
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(receipt, ensure_ascii=False))],
                structuredContent=receipt,
            )
        try:
            result = await self.execute(cid, name, a, scope, revision, session=session)
        except Exception as exc:
            with self.store.tx() as db:
                self.store.event(db, None, cid, scope.project, name, "failed", str(exc)[:800])
            raise
        with self.store.tx() as db:
            state, log = self.describe(result)
            self.store.event(db, None, cid, scope.project, name, state, self._activity_summary(name, a, scope), log)
        return result

    @staticmethod
    def describe(result):
        data = result.structuredContent or {}
        if data.get("interrupted_by_owner"):
            return "interrupted", None
        # Log task output on explicit status reads. Never persist bearer download URLs in the activity feed.
        state = data.get("state")
        if state in ("running", "pending", "failed", "cancelled", "timed_out", "interrupted"):
            status = state
        else:
            status = (
                "failed"
                if data.get("exit_code") not in (None, 0) or data.get("timed_out")
                else "succeeded"
            )
        log = data.get("log_tail") or data.get("stderr") or data.get("stdout")
        if not log:
            log = data.get("result") if isinstance(data.get("result"), str) else None
        return status, log[-1600:] if isinstance(log, str) else None

    def bind_job(self, stop, state):
        call_id, approval_id, cid = executing_job.get()
        self.store.bind_local_job(self.instance, call_id, approval_id, cid)
        self.local_jobs[call_id] = (stop, state)

    async def monitor_jobs(self):
        while True:
            if self.local_jobs:
                try:
                    requested = self.store.requested_stops(self.instance)
                    for call_id, (stop, state) in list(self.local_jobs.items()):
                        if call_id in requested and state() == "running":
                            await stop()
                        status = state()
                        if status != "running" and call_id in self.background_jobs:
                            self.background_jobs.remove(call_id)
                            self.store.finish_tool_call(self.instance, call_id, status, background=True)
                            self.local_jobs.pop(call_id)
                except Exception:
                    logger.exception("Could not update local job state")
            await asyncio.sleep(.12)

    @staticmethod
    def _activity_summary(name, args, scope):
        if name == "run_command":
            raw_cmd = str((args or {}).get("command") or "").strip()
            if raw_cmd:
                compact_cmd = " ".join(raw_cmd.split())
                if len(compact_cmd) > 600:
                    compact_cmd = compact_cmd[:597] + "…"
                cwd = str(scope.targets[0]).strip() if scope and getattr(scope, "targets", None) else ""
                if cwd:
                    return f"{compact_cmd} · {cwd}"[:2000]
                return compact_cmd[:2000]
        return scope.summary()

    @staticmethod
    def _call_summary(name, args, scope):
        if name == "run_command":
            cmd = str((args or {}).get("command") or "").strip().splitlines()
            if cmd:
                first = " ".join(cmd[0].split())
                if first:
                    return first[:96]
        if name in ("git_read", "git_exec"):
            sub = str((args or {}).get("action") or (args or {}).get("subcommand") or "").strip()
            extra = [str(x) for x in ((args or {}).get("args") or [])[:2] if isinstance(x, str) and x.strip()]
            text = " ".join([sub, *extra]).strip()
            if text:
                return text[:96]
        if name == "search_files":
            q = str((args or {}).get("query") or "").strip()
            if q:
                return q[:96]
        if name == "run_task":
            task = str((args or {}).get("task") or "").strip()
            if task:
                return task[:96]
        if scope and getattr(scope, "targets", None):
            target = str(scope.targets[0] or "").strip()
            if target:
                parts = [p for p in target.replace("\\", "/").split("/") if p]
                short = "/".join(parts[-2:]) if len(parts) > 2 else target
                return short[:96]
        return None

    async def execute(self, cid, name, args, scope, revision, signature=(), approval_id=None, session=None):
        token = path_bindings.set({})
        try:
            return await self._execute_bound(cid, name, args, scope, revision, signature, approval_id, session)
        finally:
            path_bindings.reset(token)

    async def _execute_bound(self, cid, name, args, scope, revision, signature, approval_id, session=None):
        tool = self.mcp._tool_manager.get_tool(name)
        current = self.resolver.resolve(cid, name, args)
        if current != scope:
            raise PermissionError("Operation target changed.")
        with self.store.tx() as db:
            rev, policy = self.store.policy(db, cid, scope.project)
            if rev != revision or scope.mode(policy) == "deny":
                raise PermissionError("Project permissions changed.")
            if session is not None:
                cur_sess = self.store.get_chat_session(db, cid, session["token"])
                if (
                    not cur_sess
                    or cur_sess["revision"] != session["revision"]
                    or self.effective_mode(scope.mode(policy), scope, cur_sess["mode"])[0] == "deny"
                ):
                    raise PermissionError("会话权限已变更，本次操作已中止。")
            if interrupted := self.owner_interruption(db, cid, tool, scope, session, deferred=approval_id is not None):
                return interrupted
            call_summary = self._call_summary(name, args, scope)
            call_id = self.store.start_tool_call(db, self.instance, scope.project, name, summary=call_summary)

        token = executing_job.set((call_id, approval_id, cid))
        status = "failed"
        try:
            result = await self._invoke_tool(tool, cid, name, args, scope, revision, signature, session=session)
            status, _ = self.describe(result)
            if call_id in self.local_jobs:
                status = self.local_jobs[call_id][1]()
            return result
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        finally:
            executing_job.reset(token)
            # A background job outlives the MCP response. Keep the same ID until exit.
            if status == "running" and call_id in self.local_jobs:
                self.background_jobs.add(call_id)
            else:
                self.local_jobs.pop(call_id, None)
                self.store.finish_tool_call(self.instance, call_id, status)

    async def _invoke_tool(self, tool, cid, name, args, scope, revision, signature, session=None):
        stamps = {path: stamp for path, stamp, *_ in signature}

        def validate_publish(path):
            if (
                not self.target_allowed(path, scope)
                or path.resolve() != path
                or (str(path) in stamps and file_stamp(path) != stamps[str(path)])
            ):
                raise PermissionError("File changed during execution.")
            if cid not in self.auth.connections():
                raise PermissionError("Connection revoked.")
            with self.store.tx() as db:
                if self.store.policy(db, cid, scope.project)[0] != revision:
                    raise PermissionError("Permission changed during execution.")
                if session is not None:
                    cur_sess = self.store.get_chat_session(db, cid, session["token"])
                    if not cur_sess or cur_sess["revision"] != session["revision"]:
                        raise PermissionError("会话权限已变更，本次操作已中止。")

        context = active_call.set((cid, scope, revision))
        plugin_tool = self.plugins.tools.get(name)
        publishes = name in {"apply_patch", "write_file", "write_files"} or (
            plugin_tool and plugin_tool.protects_publish
        )
        publish_token = before_publish.set(validate_publish if publishes else None)
        binding = reply_session.set(session["token"] if name == "run_command" and session else None)
        try:
            raw = await tool.run(args)
        finally:
            reply_session.reset(binding)
            before_publish.reset(publish_token)
            active_call.reset(context)
        if name == "file_access_scope":
            with self.store.tx() as db:
                raw["registered_projects"] = [
                    p
                    for p in self.projects.config["projects"]
                    if self.store.policy(db, cid, p)[1].get("read", "deny") != "deny"
                ]
        if name == "run_task":
            self.remember_handle(raw["job_id"], "task", cid, scope)
        if plugin_tool and plugin_tool.on_result:
            plugin_tool.on_result(self, cid, name, scope, raw)
        converted = tool.fn_metadata.convert_result(raw)
        blocks, data = converted if isinstance(converted, tuple) else (converted, None)
        result = types.CallToolResult(content=blocks, structuredContent=data)
        if executing_job.get()[1] is None:
            return self.attach_notes(result, self.store.claim_pending_notes(cid, name, session["token"] if session else None), raw)
        return result

    def remember_handle(self, key, kind, cid, scope):
        with self.store.tx() as db:
            db.execute(
                "INSERT INTO handles VALUES (?,?,?,?,?,?)",
                (key, kind, cid, scope.project, scope.permissions[0], scope.targets[0]),
            )

    def status(self, cid, aid):
        with self.store.tx() as db:
            self.store.expire(db)
            row = db.execute("SELECT * FROM approvals WHERE id=? AND cid=?", (aid, cid)).fetchone()
            if not row:
                raise Problem("not_found", "Unknown approval.")
            reply = {"id": aid, "status": "running" if row["status"] == "approved" else row["status"]}
            if row["result"] and self.store.policy(db, cid, row["project"])[0] == row["revision"]:
                original = types.CallToolResult.model_validate_json(row["result"])
                reply["result"] = original.structuredContent
                if original.structuredContent and original.structuredContent.get("interrupted_by_owner"):
                    reply["interrupted_by_owner"] = True
                receipt = types.TextContent(type="text", text=json.dumps(reply, ensure_ascii=False))
                return types.CallToolResult(
                    content=[receipt, *original.content], structuredContent=reply
                )
            return reply

    async def run_approved(self, row):
        with self.projects.snapshot():
            return await self._snapshot_run_approved(row)

    async def _snapshot_run_approved(self, row):
        aid, cid, name = row["id"], row["cid"], row["action"]
        try:
            self.identity(cid)
            args = json.loads(row["args"])
            scope = self.resolver.resolve(cid, name, args)
            signature, _ = await asyncio.to_thread(preview, name, args, scope)
            with self.store.tx() as db:
                self.store.expire(db)
                latest = db.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
                if latest["status"] != "approved":
                    return
                rev, policy = self.store.policy(db, cid, scope.project)
                snapshot = json.loads(latest["snapshot"])
                # Legacy rows stored only the file fingerprint and support single approval.
                expected_mode = "ask"
                sess_snap = None
                decision = None
                if isinstance(snapshot, dict):
                    decision = snapshot.get("decision")
                    if decision in ("allow_all", "allow_similar"):
                        expected_mode = "allow"
                    expected_permissions = tuple(snapshot["permissions"])
                    expected_signature = snapshot["signature"]
                    sess_snap = snapshot.get("session")
                else:
                    expected_permissions = scope.permissions
                    expected_signature = snapshot
                cur_sess = None
                session_ok = True
                if isinstance(sess_snap, dict):
                    cur_sess = self.store.get_chat_session(db, cid, sess_snap.get("token"))
                    session_ok = bool(cur_sess and cur_sess["revision"] == sess_snap.get("revision"))
                proj_mode = scope.mode(policy)
                eff_mode, _ = self.effective_mode(proj_mode, scope, cur_sess["mode"] if cur_sess else None)
                mode_ok = (
                    (proj_mode == "allow" and eff_mode != "deny")
                    if decision in ("allow_all", "allow_similar")
                    else (eff_mode == expected_mode)
                )
                if (
                    scope.project != row["project"]
                    or scope.permissions != expected_permissions
                    or not session_ok
                    or not mode_ok
                    or rev != latest["revision"]
                    or scope.targets != json.loads(row["targets"])
                    or signature != expected_signature
                    or scope.impact != row["impact"]
                ):
                    self.store.finish(db, row, "stale", "目标或权限已变化，须重新请求。")
                    return
                db.execute("UPDATE approvals SET status='running' WHERE id=?", (aid,))
            self.identity(cid)
            result = await self.execute(cid, name, args, scope, rev, signature, aid, session=cur_sess)
        except Exception as exc:
            with self.store.tx() as db:
                state = db.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()[0]
                if state in ("running", "approved"):
                    self.store.finish(
                        db, row, "failed" if state == "running" else "stale", str(exc)[:800]
                    )
            return
        state, log = self.describe(result)
        with self.store.tx() as db:
            status = state if state in ("failed", "interrupted") else "succeeded"
            self.store.finish(
                db, row, status, self._activity_summary(name, args, scope) + " · " + state, result.model_dump_json(), log
            )

    async def worker(self):
        with self.store.tx() as db:
            for r in db.execute(
                "SELECT * FROM approvals WHERE instance=? AND status='running'", (self.instance,)
            ).fetchall():
                self.store.finish(db, r, "failed", "服务在执行中断开，结果未知。")
        next_cleanup = next_sync = 0
        while True:
            try:
                if time.time() >= next_sync:
                    self.sync_links()
                    next_sync = time.time() + 5
                with self.store.tx() as db:
                    self.store.expire(db)
                    if time.time() >= next_cleanup:
                        cutoff = time.time() - 86400 * 7
                        db.execute(
                            "DELETE FROM approvals WHERE created<? AND status NOT IN ('approved','pending','running')",
                            (cutoff,),
                        )
                        db.execute("DELETE FROM activity WHERE created<?", (cutoff,))
                        next_cleanup = time.time() + 3600
                    row = db.execute(
                        "SELECT * FROM approvals WHERE instance=? AND status='approved' ORDER BY created LIMIT 1",
                        (self.instance,),
                    ).fetchone()
                if row:
                    await self.run_approved(row)
                    continue
            except Exception:
                logger.exception("Local approval worker failed")
            await asyncio.sleep(0.3)

    def attach(self, app):
        if cancellation := getattr(self.mcp, "command_cancellation", None):
            cancellation.install(app, self.mcp.settings.streamable_http_path)
        original = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(app):
            async with original(app) as state:
                monitor = asyncio.create_task(self.monitor_jobs())
                worker = asyncio.create_task(self.worker())
                try:
                    yield state
                finally:
                    monitor.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await monitor
                    worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker

        app.router.lifespan_context = lifespan
