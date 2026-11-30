"""Spec entrypoints stay explicit, non-fallback and consistent across APIs."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import evoflow_sdk
import workflow
import workflow_layout


class OrchestrationEntrypointsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db = workflow.WorkflowDB(Path(self.tmp.name) / "app.sqlite3")
        self.addCleanup(self.db.close)
        self.project = self.db.create_task("Orchestration entrypoints", base_dir=str(Path(self.tmp.name) / "project"))
        workflow_layout.ensure_schema(self.db)

    def test_spec_plan_compiles_without_legacy_template_lookup_and_preview_does_not_save(self):
        compiled = {"name": "Arbitrary", "description": "Goal", "nodes": [{"id": "x"}],
                    "edges": [], "order": ["x"], "unresolved": [], "spec_hash": "hash"}
        initial_layout = workflow_layout.state(self.db, self.project).get("layout")
        with patch("workflow_orchestration.compile_proposal", return_value=compiled) as compile_spec, \
                patch.object(evoflow_sdk, "_find_custom_workflow", side_effect=AssertionError("template fallback")):
            result = evoflow_sdk.evoflow_plan(self.db, self.project, {"spec": {"spec_version": 1}, "auto_start": False})
        compile_spec.assert_called_once()
        self.assertEqual(result["plan_source"], "orchestration_proposal")
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["layout"]["nodes"], compiled["nodes"])
        self.assertEqual(workflow_layout.state(self.db, self.project).get("layout"), initial_layout)

    def test_empty_spec_is_passed_to_compiler_instead_of_legacy_graph(self):
        with patch("workflow_orchestration.compile_proposal", return_value={
                "name": "", "description": "", "nodes": [], "edges": [], "order": [],
                "unresolved": [{"code": "missing_nodes", "message": "Add nodes"}]} ) as compile_spec:
            result = evoflow_sdk.evoflow_plan(self.db, self.project, {"spec": {}})
        compile_spec.assert_called_once_with({}, db=self.db, project_id=self.project)
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["unresolved"][0]["code"], "missing_nodes")

    def test_workflow_create_spec_uses_same_save_path(self):
        expected = {"ok": True, "status": "configured", "plan_source": "orchestration_proposal"}
        with patch.object(evoflow_sdk, "evoflow_plan", return_value=expected) as plan:
            result = workflow._tool_impl("workflow_create", self.db, self.project,
                                         {"spec": {"spec_version": 1}, "auto_start": False})
        plan.assert_called_once_with(self.db, self.project, {"spec": {"spec_version": 1}, "auto_start": False}, save=True)
        self.assertEqual(result, expected)

    def test_schema_includes_real_project_capability_snapshot(self):
        snapshot = {"version": 1, "project_id": self.project, "tools": [], "skills": [], "executors": []}
        with patch.object(evoflow_sdk, "evoflow_snapshot", return_value=snapshot) as get_snapshot:
            result = evoflow_sdk.platform_call(self.db, self.project, "workflow.schema", {"assistant_id": "a"})
        get_snapshot.assert_called_once_with(self.db, self.project, "a")
        self.assertEqual(result["result"]["capability_snapshot"], snapshot)

    def test_legacy_schema_without_project_keeps_stage_role_contract(self):
        result = evoflow_sdk.platform_call(self.db, "", "workflow.schema", {})
        self.assertIn("stages", result["result"])
        self.assertIn("roles", result["result"])
        self.assertNotIn("capability_snapshot", result["result"])


if __name__ == "__main__":
    unittest.main()
