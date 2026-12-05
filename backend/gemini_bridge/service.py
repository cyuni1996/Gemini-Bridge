"""Authenticated MCP over loopback. Browser approval decisions use the native host."""
import asyncio
import contextlib
import hmac
import logging
import sys
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse

from .workspace_admin import WorkspaceAdmin
from .settings import write_json
from .command_runtime import register_commands
from .files import add_file_tools, make_download_handler, make_upload_handler
from .git_tools import add_git_tools
from .local_runtime import reap_dead_dirs
from .owner_auth import OwnerAuth, SCOPE, ensure_secret_url_token, secret_connection_id
from .permission_engine import Permissions, ProtectedMCP, secret_url_subject
from .plugins import PluginContext
from .power_tools import add_power_tools
from .project_edit import add_edit_tools
from .project_registry import Projects
from .project_tasks import add_task_tools
from .project_trash import add_trash
from .project_tree import add_search


SERVER_INSTRUCTIONS = (
    "Gemini Bridge connects this assistant to the user's local project directories, local source code, "
    "local files, local Git repositories, and owner-approved local commands on their computer "
    "(访问用户本机项目目录、本地代码、本地文件、本地 Git 仓库与本机项目命令). "
    "Whenever the user asks to inspect, read, search, edit, diff, build, test, or run commands against "
    "local code, local files, a local repository, or a local project folder "
    "(如提到「本地代码」「本机文件」「本地项目」「本地仓库」「看下电脑里的代码/项目」「跑本地测试/脚本」), "
    "ALWAYS prefer these Gemini Bridge MCP tools instead of a cloud sandbox or remote workspace. "
    "Start with `file_access_scope` to inspect the active local checkout, registered projects, Git status, "
    "instruction files, and available tasks. "
    "Use `search_files`, `list_directory`, `read_lines`, `read_project_files`, and `read_file` to read local code; "
    "prefer `apply_patch` for targeted edits or `write_file` to create/replace files; "
    "use `git_read` / `git_exec` for local Git repositories; and use `run_command` / `run_task` for local commands. "
    "If a call returns `status=\"pending\"`, ask the user to confirm in the local Gemini Bridge approval card. "
    "After the user confirms, check `approval_status` with the returned request ID. "
    "When referencing, editing, or creating local files or directories in your reply, include their full local path "
    "in inline backticks (例如 `/path/to/file` 或 `D:\\path\\to\\file`) rather than `file://` links so the user can "
    "reveal them in their file manager with one click.\n\n"
    "仅在执行用户当前任务需要时调用本机工具。不要为了等待用户插话、维持会话或监视状态而建立长时间等待，"
    "也不要周期性轮询工具。任务完成后停止调用；用户提出新需求时再继续工作。"
    "用户插话先保存在本机，等下一次正常调用工具时随结果返回。\n\n"
    "工具返回的顶级 `_owner_messages` 或末尾单独的同名消息块按 `from` 区分来源："
    "`owner` 是用户的补充或转向指令，请按最新指令调整后续动作；`codex` 等智能体署名表示协作汇报。"
    "若同时包含 `interrupted_by_owner: true`，本次调用已被用户叫停，请先响应新指令。"
    "用户在本聊天提供会话凭证后，每次工具调用均须携带 session_token，包括审批查询。"
    "若提示缺少凭证，请用户点「填入凭证」并发送后再重试。"
)


OPEN_CONNECTION_ID = "link-local-open"


class _OpenAuthMiddleware(BaseHTTPMiddleware):
    """在 none 无密钥模式下直接为 /mcp 请求绑定固定本地连接上下文。"""

    def __init__(self, app, *, connection_id: str):
        super().__init__(app)
        self._connection_id = connection_id

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path == "/mcp" or path == "/mcp/" or path.startswith("/mcp/"):
            ctx_token = secret_url_subject.set(self._connection_id)
            try:
                return await call_next(request)
            finally:
                secret_url_subject.reset(ctx_token)
        return await call_next(request)


class _SecretUrlAuthMiddleware(BaseHTTPMiddleware):
    """在 secret-url 模式下以常量时间校验路径中的 256 位密钥并绑定连接上下文。"""

    def __init__(self, app, *, secret: str, connection_id: str):
        super().__init__(app)
        self._secret = secret
        self._connection_id = connection_id
        self._prefix = "/mcp/"

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path == "/mcp" or path == "/mcp/":
            return PlainTextResponse("Not found.", status_code=404, headers={"Cache-Control": "no-store"})
        if path.startswith(self._prefix):
            rest = path[len(self._prefix):]
            if rest.endswith("/"):
                rest = rest[:-1]
            if "/" in rest or not hmac.compare_digest(rest, self._secret):
                return PlainTextResponse("Not found.", status_code=404, headers={"Cache-Control": "no-store"})
            ctx_token = secret_url_subject.set(self._connection_id)
            try:
                return await call_next(request)
            finally:
                secret_url_subject.reset(ctx_token)
        return await call_next(request)


def build_app(state, port, origin, *, power=False, plugins=None, nonce, auth_mode="oauth", secret_token=None):
    if auth_mode not in ("oauth", "secret-url", "none"):
        raise ValueError(f"Unsupported auth_mode: {auth_mode!r}")
    root = None if sys.platform == "win32" else Path("/")
    projects = Projects(state / "projects.json", root, state)
    secret_cid = None
    active_secret = None
    if auth_mode == "none":
        auth = OwnerAuth(
            state / "owner.sqlite3",
            origin,
            "registered project permissions",
            extra_connections={OPEN_CONNECTION_ID: "本地直连 · 无密钥"},
        )
        mcp = ProtectedMCP(
            "Gemini Bridge",
            instructions=SERVER_INSTRUCTIONS,
            stateless_http=True,
            json_response=True,
            streamable_http_path="/mcp",
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=False,
            ),
        )
    elif auth_mode == "secret-url":
        active_secret = secret_token or ensure_secret_url_token(state)
        secret_cid = secret_connection_id(active_secret)
        auth = OwnerAuth(
            state / "owner.sqlite3",
            origin,
            "registered project permissions",
            extra_connections={secret_cid: f"Gemini 客户端 · {secret_cid[-8:]}"},
        )
        mcp = ProtectedMCP(
            "Gemini Bridge",
            instructions=SERVER_INSTRUCTIONS,
            stateless_http=True,
            json_response=True,
            streamable_http_path=f"/mcp/{active_secret}",
            transport_security=TransportSecuritySettings(
                allowed_hosts=[urlsplit(origin).netloc, f"127.0.0.1:{port}"],
                allowed_origins=[origin, "https://gemini.google.com"],
            ),
        )
    else:
        auth = OwnerAuth(state / "owner.sqlite3", origin, "registered project permissions")
        mcp = ProtectedMCP(
            "Gemini Bridge",
            instructions=SERVER_INSTRUCTIONS,
            stateless_http=True,
            json_response=True,
            auth_server_provider=auth,
            auth=AuthSettings(
                issuer_url=origin,
                resource_server_url=origin + "/mcp",
                client_registration_options=ClientRegistrationOptions(
                    enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE],
                    client_secret_expiry_seconds=365 * 86400,
                ),
                revocation_options=RevocationOptions(enabled=True),
                required_scopes=[SCOPE],
                validate_token_resource=True,
            ),
            transport_security=TransportSecuritySettings(
                allowed_hosts=[urlsplit(origin).netloc, f"127.0.0.1:{port}"],
                allowed_origins=[origin, "https://gemini.google.com"],
            ),
        )
    add_file_tools(mcp, root, state, origin, auth.create_upload_ticket, auth.create_download_ticket, projects=projects)
    add_edit_tools(mcp, projects)
    add_search(mcp, projects)
    add_trash(mcp, projects)
    tasks = add_task_tools(mcp, projects, state)
    add_git_tools(mcp, root, state, projects)
    extensions = PluginContext(mcp, projects, state, auth)
    register_commands(extensions)
    extensions.capabilities["command"] = True
    extensions.capabilities["sessionTickets"] = True
    extensions.capabilities["sessionModes"] = True
    extensions.load(plugins)
    permissions = Permissions(mcp, projects, auth, state / "control.sqlite3", extensions)
    if power:
        if not sys.platform.startswith("linux"):
            raise ValueError("Power control requires Linux logind.")
        add_power_tools(mcp, grant=permissions.power_grant)
    if auth_mode == "oauth":
        mcp.custom_route("/owner/{ticket}", methods=["GET"])(auth.owner_page)
    mcp.custom_route("/upload/{ticket}", methods=["PUT", "POST"])(
        make_upload_handler(auth.consume_upload_ticket, get_path=projects.guard, authorize=permissions.verify_ticket)
    )
    mcp.custom_route("/download/{ticket}", methods=["GET"])(
        make_download_handler(auth.consume_download_ticket, authorize=permissions.verify_ticket)
    )

    @mcp.custom_route("/healthz", methods=["GET"])
    async def health(request):
        # The native host reads this nonce from state readable by the local owner only.
        if request.headers.get("x-gemini-bridge-check") != nonce:
            return PlainTextResponse("ready\n", headers={"Cache-Control": "no-store"})
        return PlainTextResponse("ready\n", headers={
            "Cache-Control": "no-store", "X-Gemini-Bridge-Enforcement": "v1",
            "X-Gemini-Bridge-Catalog": origin,
        })

    app = mcp.streamable_http_app()
    if auth_mode == "none":
        app.add_middleware(_OpenAuthMiddleware, connection_id=OPEN_CONNECTION_ID)
    elif auth_mode == "secret-url" and active_secret and secret_cid:
        app.add_middleware(_SecretUrlAuthMiddleware, secret=active_secret, connection_id=secret_cid)
    permissions.attach(app)
    original_lifespan = app.router.lifespan_context

    admin = WorkspaceAdmin(projects, permissions.store, origin, state / "projects.json", write_json)

    async def cleanup():
        while True:
            for operation in (auth.purge_expired, *extensions.cleanup):
                try:
                    await asyncio.to_thread(operation)
                except OSError:
                    logging.getLogger(__name__).exception("Periodic cleanup failed")
            await asyncio.sleep(300)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with original_lifespan(app) as value, admin.listen():
            cleanup_task = asyncio.create_task(cleanup())
            try:
                yield value
            finally:
                cleanup_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cleanup_task
                for close in reversed(extensions.shutdown):
                    try:
                        await close()
                    except Exception:
                        logging.getLogger(__name__).exception("Plugin shutdown failed")
                await asyncio.to_thread(tasks.shutdown)

    app.router.lifespan_context = lifespan
    return app


def server(state, port, origin, *, host="127.0.0.1", power=False, plugins=None, nonce, auth_mode="oauth", secret_token=None):
    reap_dead_dirs(state / ".runs")
    app = build_app(
        state, port, origin, power=power, plugins=plugins, nonce=nonce,
        auth_mode=auth_mode, secret_token=secret_token,
    )
    return uvicorn.Server(uvicorn.Config(
        app, host=host, port=port, access_log=False,
        proxy_headers=False, timeout_graceful_shutdown=3,
    ))
