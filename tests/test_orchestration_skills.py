"""Discovery, resource reads and safe seeding for built-in orchestration skills."""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _name in ("database", "workspace-core", "workspace-service", "connectors", "ai-runtime"):
    sys.path.insert(0, str(_ROOT / "packages" / _name))

import capabilities  # noqa: E402
import paths  # noqa: E402
import workflow  # noqa: E402


class OrchestrationSkillsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self.temp.name) / "skills.sqlite3"
        self.previous_db = os.environ.get("RESEARCH_WORKBENCH_DB")
        os.environ["RESEARCH_WORKBENCH_DB"] = str(self.db_path)
        self.db = workflow.WorkflowDB(self.db_path)

    def tearDown(self):
        self.db.close()
        if self.previous_db is None:
            os.environ.pop("RESEARCH_WORKBENCH_DB", None)
        else:
            os.environ["RESEARCH_WORKBENCH_DB"] = self.previous_db
        self.temp.cleanup()

    def test_skill_is_discoverable_and_default_enabled_for_steward_only(self):
        with patch.object(capabilities, "skill_roots", return_value=[
            ("builtin", _ROOT / ".agents" / "skills")
        ]):
            items = {item["id"]: item for item in capabilities.list_skills()}
        item = items["workflow-orchestration"]
        self.assertIn("DAG", item["description"])
        self.assertTrue(capabilities.enabled(self.db, "builtin-steward", "skill", item["id"],
                                             item_scope="builtin"))
        self.assertFalse(capabilities.enabled(self.db, "builtin-searcher", "skill", item["id"],
                                              item_scope="builtin"))
        with patch.object(capabilities, "list_skills", return_value=list(items.values())):
            self.assertIn("workflow-orchestration", capabilities.skill_context(self.db, "builtin-steward"))
            self.assertNotIn("workflow-orchestration", capabilities.skill_context(self.db, "builtin-searcher"))

    def test_steward_can_read_bundled_reference_resource(self):
        with patch.object(capabilities, "skill_roots", return_value=[
            ("builtin", _ROOT / ".agents" / "skills")
        ]):
            result = capabilities.invoke_tool(
                self.db, "builtin-steward", "skill_read",
                {"skill_id": "workflow-orchestration", "resource": "references/specification.md"},
            )
        self.assertEqual(result["resource"], "references/specification.md")
        self.assertIn("workflow.schema", result["content"])
        with self.assertRaises(PermissionError):
            capabilities.invoke_tool(
                self.db, "builtin-searcher", "skill_read",
                {"skill_id": "workflow-orchestration"},
            )

    def test_seed_copies_resources_idempotently_without_overwriting_edits(self):
        with tempfile.TemporaryDirectory() as root:
            root = pathlib.Path(root)
            destination = root / ".agents" / "skills" / "workflow-orchestration" / "SKILL.md"
            destination.parent.mkdir(parents=True)
            destination.write_text("user customization\n", encoding="utf-8")
            capabilities.install_steward_skill(root)
            self.assertEqual(destination.read_text(encoding="utf-8"), "user customization\n")
            seeded_resource = destination.parent / "references" / "specification.md"
            expected = (_ROOT / ".agents" / "skills" / "workflow-orchestration" /
                        "references" / "specification.md").read_bytes()
            self.assertEqual(seeded_resource.read_bytes(), expected)
            seeded_resource.write_text("resource edit\n", encoding="utf-8")
            capabilities.install_steward_skill(root)
            self.assertEqual(seeded_resource.read_text(encoding="utf-8"), "resource edit\n")

    def test_seed_refuses_symlinked_skill_path(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            root, outside = pathlib.Path(root), pathlib.Path(outside)
            link = root / ".agents" / "skills" / "workflow-orchestration"
            link.parent.mkdir(parents=True)
            try:
                link.symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("directory symlinks are unavailable")
            with self.assertRaises(ValueError):
                capabilities.install_steward_skill(root)
            self.assertFalse((outside / "SKILL.md").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
