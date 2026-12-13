from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from backend import main
from menu_app import store

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def rpc(client, path, key, method, params=None):
    headers = dict(HEADERS)
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post(path, headers=headers, content=json.dumps(body))


def tool_names(client, path, key):
    response = rpc(client, path, key, "tools/list")
    assert response.status_code == 200, response.text
    return {tool["name"] for tool in response.json()["result"]["tools"]}


def call(client, path, key, name, arguments):
    response = rpc(client, path, key, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def payload(result):
    return json.loads(result["content"][0]["text"])


class McpTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        data_dir = Path(self._tmp.name)
        self._patches = [
            patch.object(store, "DATA_DIR", data_dir),
            patch.object(store, "DB_PATH", data_dir / "menu.db"),
            patch.object(main, "startup"),
            patch.object(main, "_week_presence", return_value={}),
            patch.object(main, "_resolve_mealie_slot_tags"),
            patch.object(main, "_cached_recipe_list", return_value=[
                {"source": "local", "id": "r1", "name": "Pâtes au poulet", "tags": ["Pâtes"], "ingredients": ["x"]},
                {"source": "mealie", "slug": "tacos", "name": "Tacos", "tags": [], "inventory_score": {"secret": 1}},
            ]),
            patch.dict(os.environ, {"MCP_USER_KEY": "user-key-test", "MCP_ADMIN_KEY": "admin-key-test"}),
        ]
        for p in self._patches:
            p.start()
        store.initialize_database()
        self.client = TestClient(main.app)
        self.client.__enter__()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_unconfigured_key_means_endpoint_does_not_exist(self) -> None:
        with patch.dict(os.environ, {"MCP_ADMIN_KEY": ""}):
            self.assertEqual(rpc(self.client, "/mcp-admin", "admin-key-test", "tools/list").status_code, 404)

    def test_missing_wrong_or_swapped_key_is_rejected(self) -> None:
        self.assertEqual(rpc(self.client, "/mcp", None, "tools/list").status_code, 401)
        self.assertEqual(rpc(self.client, "/mcp", "nope", "tools/list").status_code, 401)
        self.assertEqual(rpc(self.client, "/mcp", "admin-key-test", "tools/list").status_code, 401)
        self.assertEqual(rpc(self.client, "/mcp-admin", "user-key-test", "tools/list").status_code, 401)

    def test_tool_sets_are_disjoint_and_have_no_delete(self) -> None:
        user = tool_names(self.client, "/mcp", "user-key-test")
        admin = tool_names(self.client, "/mcp-admin", "admin-key-test")
        self.assertIn("get_week_menu", user)
        self.assertIn("set_meal", user)
        self.assertFalse(user & admin)
        self.assertIn("refresh_mealie_and_presence_caches", admin)
        for name in user | admin:
            self.assertNotIn("delete", name)

    def test_regular_api_still_works(self) -> None:
        self.assertEqual(self.client.get("/api/health").json()["status"], "ok")

    def test_plan_a_meal_then_read_week_and_clear(self) -> None:
        # 2027-01-13 est un mercredi : la semaine commence le lundi 2027-01-11.
        result = call(self.client, "/mcp", "user-key-test", "set_meal",
                      {"slot_date": "2027-01-13", "recipe_name": "Soupe maison"})
        self.assertFalse(result.get("isError"), result)
        week = payload(call(self.client, "/mcp", "user-key-test", "get_week_menu", {"any_date": "2027-01-15"}))
        self.assertEqual(week["plan"]["week_start"], "2027-01-11")
        self.assertEqual([s["recipe_name"] for s in week["slots"]], ["Soupe maison"])
        cleared = call(self.client, "/mcp", "user-key-test", "clear_meal", {"slot_date": "2027-01-13"})
        self.assertFalse(cleared.get("isError"), cleared)
        week = payload(call(self.client, "/mcp", "user-key-test", "get_week_menu", {"any_date": "2027-01-13"}))
        self.assertEqual(week["slots"], [])

    def test_search_recipes_returns_compact_fields_only(self) -> None:
        found = payload(call(self.client, "/mcp", "user-key-test", "search_recipes", {"query": "taco"}))
        self.assertEqual([r["name"] for r in found["recipes"]], ["Tacos"])
        self.assertNotIn("inventory_score", found["recipes"][0])
        self.assertNotIn("ingredients", str(found))

    def test_invalid_input_is_refused_without_writing(self) -> None:
        for name, args in (("set_meal", {"slot_date": "pas-une-date", "recipe_name": "x"}),
                           ("set_meal", {"slot_date": "2027-01-13", "recipe_name": "x", "slot_kind": "inconnu"}),
                           ("set_meal", {"slot_date": "2027-01-13", "recipe_name": "x", "recipe_source": "mealie"}),
                           ("set_meal", {"slot_date": "2027-01-13", "recipe_name": "x", "slot_kind": "away"}),
                           ("get_month_menu", {"year": 2027, "month": 13}),
                           ("swap_meals", {"slot_id_a": "inconnu", "slot_id_b": "inconnu2"})):
            result = call(self.client, "/mcp", "user-key-test", name, args)
            self.assertTrue(result["isError"], (name, result))
        week = payload(call(self.client, "/mcp", "user-key-test", "get_week_menu", {"any_date": "2027-01-13"}))
        self.assertEqual(week["slots"], [])

    def test_admin_recipe_meta_needs_something_to_change(self) -> None:
        result = call(self.client, "/mcp-admin", "admin-key-test", "update_recipe_notes_and_flags",
                      {"mealie_slug": "tacos"})
        self.assertTrue(result["isError"])


if __name__ == "__main__":
    unittest.main()
