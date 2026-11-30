import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import project_bindings
import research_setup
import workflow
import workflow_layout


class ResearchSetupOrchestrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db = workflow.WorkflowDB(Path(self.tmp.name) / 'app.sqlite3')
        self.addCleanup(self.db.close)
        self.project = self.db.create_task('Generic setup', base_dir=str(Path(self.tmp.name) / 'project'))
        self.binding = project_bindings.register(self.db, self.project, 'assistant', 'builtin-steward')
        self.spec = {'spec_version': 1, 'goal': 'Write a resource plan', 'nodes': [
            {'id': 'planner', 'goal': 'Plan resources', 'executor_binding_id': self.binding['id'],
             'tools': ['project_artifact_write'], 'output_artifacts': ['plan']}],
            'artifacts': [{'artifact_id': 'plan', 'relative': 'plan.md', 'media_type': 'text/markdown', 'visibility': 'reader'}]}

    def test_explicit_setup_never_applies_domain_template_and_is_idempotent(self):
        args = {'spec': self.spec, 'auto_start_graph': False, 'request_key': 'generic-setup'}
        with patch.object(research_setup, '_literature_contract', side_effect=AssertionError('domain fallback')):
            first = research_setup.configure(self.db, args, project_id=self.project)
            second = research_setup.configure(self.db, args, project_id=self.project)
        self.assertTrue(first['ok'])
        self.assertTrue(second['reused'])
        self.assertEqual(first['layout_id'], second['layout_id'])
        self.assertEqual(first['plan_source'], 'orchestration_proposal')
        layout = workflow_layout.state(self.db, self.project)['layout']
        self.assertEqual([node['id'] for node in layout['nodes']], ['planner'])
        self.assertEqual(layout['nodes'][0]['output_contract']['required_files'], ['plan.md'])

    def test_missing_project_is_unresolved_without_creating_project(self):
        count = len(self.db.tasks())
        result = research_setup.configure(self.db, {'spec': self.spec})
        self.assertEqual(result['status'], 'unresolved')
        self.assertEqual(result['unresolved'][0]['code'], 'missing_project')
        self.assertEqual(len(self.db.tasks()), count)
