import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "grant-pegasus-eof-guard-permission.py"
SPEC = importlib.util.spec_from_file_location("eof_guard_permission_granter", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
permission_granter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(permission_granter)

PLUGIN_PATH = "/home/serg/.config/zellij/plugins/pegasus-eof-guard.wasm"
CANONICAL_NODE = (
    f'"{PLUGIN_PATH}" {{\n'
    "    ReadApplicationState\n"
    "    ChangeApplicationState\n"
    "    WriteToStdin\n"
    "}\n"
)
TAB_BAR_NODE = (
    '"/home/serg/.config/zellij/plugins/pegasus-tab-bar.wasm" {\n'
    "    ReadApplicationState\n"
    "    ChangeApplicationState\n"
    "}\n"
)


class PermissionCacheTests(unittest.TestCase):
    def test_default_plugin_path_is_the_installed_eof_guard(self):
        self.assertEqual(permission_granter.DEFAULT_PLUGIN_PATH, PLUGIN_PATH)

    def test_canonical_node_grants_exactly_the_three_required_permissions(self):
        self.assertEqual(permission_granter.permission_node(PLUGIN_PATH), CANONICAL_NODE)

    def test_update_appends_the_node_to_an_empty_cache(self):
        self.assertEqual(permission_granter.update_cache("", PLUGIN_PATH), CANONICAL_NODE)

    def test_update_appends_after_content_without_a_final_newline(self):
        original = TAB_BAR_NODE.rstrip("\n")

        updated = permission_granter.update_cache(original, PLUGIN_PATH)

        self.assertEqual(updated, TAB_BAR_NODE + CANONICAL_NODE)

    def test_update_replaces_only_this_plugins_entry_and_preserves_unrelated_content(self):
        unrelated_before = (
            '"file:other-plugin.wasm" {\n    OpenFiles\n}\n// retained comment\n' + TAB_BAR_NODE
        )
        unrelated_after = '"another-plugin.wasm" {\r\n\tRunCommands\r\n}\r\n\n\n'
        original = (
            unrelated_before
            + f'"{PLUGIN_PATH}" {{\n    OpenFiles\n    ReadApplicationState\n}}\n'
            + unrelated_after
        )

        updated = permission_granter.update_cache(original, PLUGIN_PATH)

        self.assertEqual(updated, unrelated_before + CANONICAL_NODE + unrelated_after)

    def test_update_does_not_touch_a_longer_path_that_contains_this_one(self):
        lookalike = f'"{PLUGIN_PATH}.bak" {{\n    RunCommands\n}}\n'
        commented = f'// "{PLUGIN_PATH}" {{ FullHdAccess }}\n'
        original = lookalike + commented

        updated = permission_granter.update_cache(original, PLUGIN_PATH)

        self.assertEqual(updated, original + CANONICAL_NODE)

    def test_update_is_idempotent(self):
        original = TAB_BAR_NODE + f'"{PLUGIN_PATH}" {{\n    WriteToStdin\n}}\n'

        once = permission_granter.update_cache(original, PLUGIN_PATH)
        twice = permission_granter.update_cache(once, PLUGIN_PATH)

        self.assertEqual(once, TAB_BAR_NODE + CANONICAL_NODE)
        self.assertEqual(twice, once)


class CommandLineTests(unittest.TestCase):
    def run_script(self, cache: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--cache", str(cache), "--plugin-path", PLUGIN_PATH],
            capture_output=True,
            text=True,
            check=True,
        )

    def test_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_creates_the_cache_file_and_its_directory(self):
        with tempfile.TemporaryDirectory() as scratch:
            cache = Path(scratch) / "zellij" / "permissions.kdl"

            result = self.run_script(cache)

            self.assertEqual(cache.read_text(encoding="utf-8"), CANONICAL_NODE)
            self.assertIn("Granted", result.stdout)

    def test_second_run_reports_no_change_and_leaves_the_file_untouched(self):
        with tempfile.TemporaryDirectory() as scratch:
            cache = Path(scratch) / "permissions.kdl"
            cache.write_bytes(TAB_BAR_NODE.encode("utf-8"))
            os.chmod(cache, 0o640)

            self.run_script(cache)
            after_first = cache.read_bytes()
            inode_after_first = cache.stat().st_ino
            second = self.run_script(cache)

            self.assertEqual(after_first, (TAB_BAR_NODE + CANONICAL_NODE).encode("utf-8"))
            self.assertEqual(cache.read_bytes(), after_first)
            self.assertEqual(cache.stat().st_ino, inode_after_first)
            self.assertEqual(cache.stat().st_mode & 0o777, 0o640)
            self.assertIn("already exact", second.stdout)

    def test_preserves_carriage_returns_of_other_nodes_on_disk(self):
        with tempfile.TemporaryDirectory() as scratch:
            cache = Path(scratch) / "permissions.kdl"
            other = b'"another-plugin.wasm" {\r\n    RunCommands\r\n}\r\n'
            cache.write_bytes(other)

            self.run_script(cache)

            self.assertEqual(cache.read_bytes(), other + CANONICAL_NODE.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
