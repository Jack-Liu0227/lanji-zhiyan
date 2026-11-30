import tempfile
import unittest
from pathlib import Path

import artifact_validation
import capabilities
import evoflow_sdk
import project_bindings
import workflow
import workflow_orchestration


def artifact(name, path, media="text/markdown", consumers=None):
    return {"artifact_id": name, "required_file": path, "media_type": media,
            "visibility": "reader", "consumers": consumers or []}


def proposal(executor_id=""):
    return {
        "spec_version": 1,
        "goal": "Operational logs: summarize item metrics and root causes.",
        "nodes": [
            {"id": "counts", "label": "Metric counts", "goal": "Compute counts",
             "executor_binding_id": executor_id, "tools": ["project_artifact_write"], "output_artifacts": ["counts"]},
            {"id": "causes", "label": "Causal categories", "goal": "Classify causes",
             "executor_binding_id": executor_id, "tools": ["project_artifact_write"], "output_artifacts": ["causes"]},
            {"id": "report", "label": "Operations report", "goal": "Combine results",
             "executor_binding_id": executor_id, "output_artifacts": ["report"]},
        ],
        "artifacts": [
            artifact("counts", "最终产物/counts.csv", "text/csv", [{"node_id": "report", "port": "counts"}]),
            artifact("causes", "最终产物/causes.json", "application/json", [{"node_id": "report", "port": "causes"}]),
            artifact("report", "最终产物/report.md"),
        ],
        "edges": [
            {"source": "counts", "target": "report", "artifact_id": "counts"},
            {"source": "causes", "target": "report", "artifact_id": "causes"},
        ],
    }


class WorkflowOrchestrationTest(unittest.TestCase):
    def test_compiles_arbitrary_parallel_task_graph_without_domain_template(self):
        compiled = workflow_orchestration.compile_proposal(proposal())
        self.assertEqual(compiled["unresolved"][0]["code"], "missing_executor")
        self.assertEqual(compiled["order"], ["counts", "causes", "report"])
        self.assertTrue(all(node["step"] == "task" for node in compiled["nodes"]))
        report = next(node for node in compiled["nodes"] if node["id"] == "report")
        self.assertEqual({item["artifact_id"] for item in report["output_contract"]["artifact_consumers"]}, {"counts", "causes"})

    def test_duplicate_producer_is_rejected(self):
        spec = proposal()
        spec["nodes"][1]["output_artifacts"] = ["counts", "causes"]
        with self.assertRaisesRegex(ValueError, "多个生产者"):
            workflow_orchestration.compile_proposal(spec)

    def test_artifact_consumers_and_edges_must_match_exactly(self):
        spec = proposal()
        spec["edges"] = spec["edges"][:1]
        with self.assertRaisesRegex(ValueError, "必须对应一条"):
            workflow_orchestration.compile_proposal(spec)

    def test_artifact_paths_reject_traversal_and_windows_absolute_paths(self):
        for path in ("../secret.md", "C:/private/report.md", "folder//report.md"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "相对路径"):
                artifact_validation.binding(artifact("bad", path))

    def test_schema_is_applied_to_each_json_artifact(self):
        spec = proposal()
        spec["artifacts"][1]["schema"] = {"type": "object", "required": ["root_cause"],
            "properties": {"root_cause": {"type": "string"}}, "additionalProperties": False}
        spec["artifacts"][1]["validators"] = [{"id": "json_schema"}]
        compiled = workflow_orchestration.compile_proposal(spec)
        binding = next(node for node in compiled["nodes"] if node["id"] == "causes")["output_contract"]["artifact_bindings"][0]
        with self.assertRaisesRegex(ValueError, "JSON"):
            artifact_validation.validate("最终产物/causes.json", "{}", {}, [binding])
        artifact_validation.validate("最终产物/causes.json", '{"root_cause":"timeout"}', {}, [binding])

    def test_malformed_or_unsupported_schema_is_rejected_before_execution(self):
        schemas = [{"type": "string", "minLength": -1}, {"type": "array", "minItems": True},
                   {"type": "object", "required": "field"}, {"properties": []},
                   {"additionalProperties": 1}, {"enum": []},
                   {"type": "object", "properties": {"value": {"pattern": "x"}}}]
        for schema in schemas:
            raw = artifact("data", "out/data.json", "application/json")
            raw["schema"] = schema
            with self.subTest(schema=schema), self.assertRaisesRegex(ValueError, "JSON|additionalProperties"):
                artifact_validation.binding(raw)

    def test_artifact_schema_version_is_independent_of_validator_version(self):
        raw = artifact("table", "outputs/table.csv", "text/csv")
        raw.update(schema_version=7, file_rules={"outputs/table.csv": {"min_rows": 1}},
                   validators=[{"id": "csv", "version": 1}])
        self.assertEqual(artifact_validation.binding(raw)["schema_version"], 7)

    def test_nonempty_unsupported_spec_inputs_are_reported_unresolved(self):
        spec = {"spec_version": 1, "goal": "Compile a graph", "nodes": [
            {"id": "a", "goal": "produce", "required_files": ["out.md"]}],
            "inputs": [{"asset_id": "asset-1"}], "desired_artifacts": ["out.md"]}
        codes = {item["code"] for item in workflow_orchestration.compile_proposal(spec)["unresolved"]}
        self.assertTrue(codes >= {"unsupported_inputs", "unsupported_desired_artifacts", "missing_executor"})

    def test_consumer_ports_are_inferred_and_unmatched_consumers_fail(self):
        spec = proposal()
        compiled = workflow_orchestration.compile_proposal(spec)
        report = next(node for node in compiled["nodes"] if node["id"] == "report")
        self.assertEqual({item["port"] for item in report["output_contract"]["artifact_consumers"]}, {"counts", "causes"})
        spec["edges"][0]["consumer_port"] = "wrong"
        with self.assertRaisesRegex(ValueError, "port"):
            workflow_orchestration.compile_proposal(spec)

    def test_unrelated_control_edge_does_not_create_artifact_consumption(self):
        spec = {"spec_version": 1, "goal": "Independent tasks", "nodes": [
            {"id": "first", "goal": "create", "required_files": ["out.md"]},
            {"id": "second", "goal": "wait", "required_files": ["next.md"]}],
            "edges": [{"source": "first", "target": "second"}]}
        compiled = workflow_orchestration.compile_proposal(spec)
        self.assertFalse(compiled["nodes"][1]["output_contract"].get("artifact_consumers"))

    def test_real_project_binding_filters_capabilities(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            db = workflow.WorkflowDB(Path(directory) / "workspace.sqlite3")
            try:
                project_id = db.create_task("Orchestration test", base_dir=str(Path(directory) / "project"))
                binding = project_bindings.register(db, project_id, "assistant", "builtin-steward")
                capabilities.list_tools(db)
                capabilities._ensure(db).execute("INSERT INTO capability_bindings VALUES(?,?,?,?)",
                    ("builtin-steward", "tool", "project_artifact_write", 0))
                db.db.commit()
                spec = {"spec_version": 1, "goal": "Write an output", "nodes": [
                    {"id": "writer", "executor_binding_id": binding["id"], "tools": ["project_artifact_write"],
                     "required_files": ["out.md"]}]}
                with self.assertRaisesRegex(ValueError, "不可用或未启用"):
                    workflow_orchestration.compile_proposal(spec, db=db, project_id=project_id)
                spec["nodes"][0]["tools"] = []
                self.assertEqual(workflow_orchestration.compile_proposal(spec, db=db, project_id=project_id)["nodes"][0]["tools"], [])
            finally:
                db.close()

    def test_contract_required_files_are_preserved(self):
        spec = {"spec_version": 1, "goal": "Write", "nodes": [
            {"id": "writer", "output_contract": {"required_files": ["declared.md"]}}]}
        self.assertEqual(workflow_orchestration.compile_proposal(spec)["nodes"][0]["output_contract"]["required_files"], ["declared.md"])

    def test_windows_path_collision_is_rejected(self):
        spec = proposal()
        spec["artifacts"][2]["required_file"] = "最终产物/COUNTS.csv"
        spec["artifacts"][2]["media_type"] = "text/csv"
        with self.assertRaisesRegex(ValueError, "冲突"):
            workflow_orchestration.compile_proposal(spec)

    def test_empty_proposal_does_not_fall_back_to_six_node_example(self):
        compiled = workflow_orchestration.compile_proposal({"spec_version": 1, "goal": "only a goal", "nodes": []})
        self.assertEqual(compiled["nodes"], [])
        self.assertEqual({item["code"] for item in compiled["unresolved"]}, {"missing_nodes", "missing_dag"})

    def test_existing_explicit_graph_keeps_compatible_shape(self):
        graph = evoflow_sdk.compile_plan_to_dag("Custom", nodes=[{"id": "a", "label": "A", "step": "task", "tools": []}], edges=[])
        self.assertEqual(graph["nodes"][0]["id"], "a")
        self.assertEqual(graph["nodes"][0]["tools"], [])
