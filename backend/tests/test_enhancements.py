import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx
from gemini_bridge.control_store import KEYS
from gemini_bridge.files import add_file_tools
from gemini_bridge.owner_auth import OwnerAuth
from gemini_bridge.permission_engine import Permissions, ProtectedMCP
from gemini_bridge.plugins import PluginContext
from gemini_bridge.project_edit import add_edit_tools
from gemini_bridge.project_registry import Projects
from gemini_bridge.project_tree import add_search
from gemini_bridge.service import OPEN_CONNECTION_ID, build_app


class _Owner(OwnerAuth):
    def connections(self):
        return {"fixture-link": "Fixture"}


class EnhancementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.p1 = root / "p1"
        self.p2 = root / "p2"
        self.state = root / "state"
        self.p1.mkdir()
        self.p2.mkdir()
        self.state.mkdir()
        (self.p1 / "a.txt").write_text("hello p1\n", encoding="utf-8")
        (self.p2 / "b.gd").write_text("func _physics_process(delta):\n\tpass\n", encoding="utf-8")
        cfg = self.state / "projects.json"
        cfg.write_text(json.dumps({
            "default": "p1",
            "projects": {
                "p1": {"root": str(self.p1), "instructions": [], "tasks": {}},
                "p2": {"root": str(self.p2), "instructions": [], "tasks": {}},
            },
        }), encoding="utf-8")
        self.projects = Projects(cfg, root, self.state)
        self.auth = _Owner(self.state / "owner.sqlite3", "https://demo.example.invalid", "fixture")
        self.mcp = ProtectedMCP("enhancement fixture")
        add_file_tools(self.mcp, root, self.state, projects=self.projects)
        add_edit_tools(self.mcp, self.projects)
        add_search(self.mcp, self.projects)
        self.engine = Permissions(
            self.mcp,
            self.projects,
            self.auth,
            self.state / "control.sqlite3",
            PluginContext(self.mcp, self.projects, self.state, self.auth),
        )
        for name in ("p1", "p2"):
            policy = dict.fromkeys(KEYS, "allow")
            policy.update(connectionId="fixture-link", tasks={}, plugins={})
            self.engine.store.save(name, policy, 0, self.projects.config["projects"], set())

    async def test_inlined_item_schemas_and_limits(self):
        tools = {t.name: t for t in await self.mcp.list_tools()}
        edit_items = tools["apply_patch"].inputSchema["properties"]["edits"]["items"]
        self.assertIn("old_text", edit_items.get("properties", {}))
        file_items = tools["read_project_files"].inputSchema["properties"]["files"]["items"]
        self.assertIn("path", file_items.get("properties", {}))
        self.assertEqual(tools["read_lines"].inputSchema["properties"]["max_lines"]["maximum"], 1000)
        self.assertIn("project", tools["list_directory"].inputSchema["properties"])
        self.assertIn("create_parents", tools["write_file"].inputSchema["properties"])
        self.assertIn("regex", tools["search_files"].inputSchema["properties"])

    async def test_multi_project_file_tools_and_create_parents(self):
        listing = await self.engine.call("fixture-link", "list_directory", {"path": ".", "project": "p2"})
        self.assertIn("b.gd", listing.content[0].text)

        read_res = await self.engine.call("fixture-link", "read_file", {"path": "b.gd", "project": "p2"})
        self.assertIn("_physics_process", read_res.content[0].text)

        await self.engine.call(
            "fixture-link",
            "create_directory",
            {"path": "nested/dir/sub", "create_parents": True, "project": "p2"},
        )
        self.assertTrue((self.p2 / "nested/dir/sub").is_dir())

        await self.engine.call(
            "fixture-link",
            "write_file",
            {"path": "deep/a/out.txt", "content": "ok", "create_parents": True, "project": "p2"},
        )
        self.assertEqual((self.p2 / "deep/a/out.txt").read_text(encoding="utf-8"), "ok")

    async def test_regex_search(self):
        res = await self.engine.call(
            "fixture-link",
            "search_files",
            {"query": r"func _.*process", "mode": "text", "regex": True, "project": "p2"},
        )
        self.assertIn("_physics_process", res.content[0].text)

        with self.assertRaisesRegex(Exception, "Invalid regular expression"):
            await self.engine.call(
                "fixture-link",
                "search_files",
                {"query": "[unclosed", "mode": "text", "regex": True, "project": "p2"},
            )

    async def test_auth_none_mode_and_open_host(self):
        app = build_app(
            self.state,
            47645,
            "http://127.0.0.1:47645",
            plugins=[],
            nonce="test-nonce",
            auth_mode="none",
        )
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Host": "custom-mapped.example.com:8443",
        }
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1.0"},
            },
        }
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://custom-mapped.example.com:8443",
            ) as client:
                resp = await client.post("/mcp", json=payload, headers=headers)
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertIn("result", body)
                self.assertEqual(body["result"]["serverInfo"]["name"], "Gemini Bridge")
                self.assertEqual(OPEN_CONNECTION_ID, "link-local-open")


if __name__ == "__main__":
    unittest.main()
