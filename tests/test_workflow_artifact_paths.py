import unittest

import workflow_artifact_paths


class WorkflowArtifactPathsTest(unittest.TestCase):
    def test_managed_paths_rewrite_artifact_contracts_and_explicit_edges(self):
        layout = {
            "nodes": [
                {"id": "producer", "output_contract": {
                    "required_files": ["value.json"],
                    "file_rules": {"value.json": {"min_chars": 2}},
                    "artifact_bindings": [{"artifact_id": "value", "relative": "value.json",
                                           "file_rules": {"value.json": {"min_chars": 2}}}],
                }},
                {"id": "consumer", "output_contract": {
                    "required_files": ["result.md"],
                    "artifact_consumers": [{"artifact_id": "value", "producer_node_id": "producer",
                                             "path": "value.json", "port": "input"}],
                }},
            ],
            "edges": [{"source": "producer", "target": "consumer", "artifact": "value.json"}],
        }
        managed = workflow_artifact_paths.bind_managed_paths(layout, run_segment="run-1")
        produced = "研究过程/run-1/producer/value.json"
        final = "最终产物/run-1/result.md"
        contract = managed["nodes"][0]["output_contract"]
        self.assertEqual(contract["required_files"], [produced])
        self.assertEqual(contract["file_rules"], {produced: {"min_chars": 2}})
        self.assertEqual(contract["artifact_bindings"][0]["relative"], produced)
        self.assertEqual(contract["artifact_bindings"][0]["file_rules"], {produced: {"min_chars": 2}})
        self.assertEqual(managed["nodes"][1]["output_contract"]["required_files"], [final])
        self.assertEqual(managed["nodes"][1]["output_contract"]["artifact_consumers"][0]["path"], produced)
        self.assertEqual(managed["edges"][0]["artifact"], produced)

    def test_control_edge_does_not_gain_artifact_path(self):
        layout = {
            "nodes": [
                {"id": "producer", "output_contract": {"required_files": ["table.csv"]}},
                {"id": "next", "output_contract": {"required_files": ["report.md"]}},
            ],
            "edges": [{"source": "producer", "target": "next"}],
        }
        managed = workflow_artifact_paths.bind_managed_paths(layout, run_segment="run-2")
        self.assertNotIn("artifact", managed["edges"][0])
