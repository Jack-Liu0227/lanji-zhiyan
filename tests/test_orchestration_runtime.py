"""Exercise artifact identity through real tasks, mocked model I/O and human acceptance."""
import unittest
from pathlib import Path
from unittest.mock import patch

import artifact_references
import evoflow_sdk
import project_tasks as tasks
import workflow
import workflow_execution
import workflow_tasks
from tests import test_workflow_output_submission as submission_fixtures


class OrchestrationRuntimeTest(unittest.TestCase):
    setUp = submission_fixtures.WorkflowOutputSubmissionTest.setUp
    call = submission_fixtures.WorkflowOutputSubmissionTest.call
    reply = submission_fixtures.WorkflowOutputSubmissionTest.reply
    execute_script = submission_fixtures.WorkflowOutputSubmissionTest.execute_script

    def test_generic_csv_does_not_inherit_filename_driven_literature_rules(self):
        spec = {'spec_version': 1, 'goal': 'Count operational events', 'nodes': [
            {'id': 'counter', 'goal': 'Count events', 'executor_binding_id': self.binding['id'],
             'tools': ['project_artifact_write'], 'output_artifacts': ['counts']}],
            'artifacts': [{'artifact_id': 'counts', 'relative': 'methods_metrics.csv', 'media_type': 'text/csv',
                           'visibility': 'reader', 'file_rules': {'methods_metrics.csv': {
                               'required_columns': ['event', 'count'], 'min_rows': 1}}}]}
        configured = evoflow_sdk.evoflow_plan(self.db, self.project, {'spec': spec}, save=True)
        flow = workflow_tasks.prepare(self.db, self.project, template_id=configured['layout']['id'])
        task_id = flow['settings']['task_ids']['counter']
        attempt = tasks.start(self.db, task_id, authority=tasks.CommandContext.ui(self.project))
        result, _ = self.execute_script(attempt['id'], [self.reply(
            self.call('project_artifact_write', {'path': 'methods_metrics.csv', 'content': 'event,count\nwarning,3\n'}, 'write'),
            self.call('workflow_submit_outputs', {'summary': 'Event counts saved.'}, 'submit'))])
        self.assertEqual(result['status'], 'awaiting_review', tasks.get_run(self.db, attempt['id']).get('error'))
        self.assertEqual(tasks.review(self.db, task_id, approved=True,
                                     authority=tasks.CommandContext.ui(self.project))['status'], 'delivered')

    def prepare(self):
        spec = {
            'spec_version': 1, 'goal': 'Analyze resource availability and report a plan',
            'nodes': [
                {'id': 'availability', 'goal': 'Save actual availability', 'executor_binding_id': self.binding['id'],
                 'tools': ['project_artifact_write'], 'output_artifacts': ['availability']},
                {'id': 'plan', 'goal': 'Read availability and write a plan', 'executor_binding_id': self.binding['id'],
                 'tools': ['project_artifact_write'], 'output_artifacts': ['plan'], 'manual_review_required': True},
            ],
            'artifacts': [
                {'artifact_id': 'availability', 'relative': 'available.json', 'media_type': 'application/json',
                 'schema_version': 2, 'visibility': 'supporting',
                 'schema': {'type': 'object', 'required': ['available'], 'properties': {'available': {'type': 'boolean'}}},
                 'consumers': [{'node_id': 'plan', 'port': 'availability'}]},
                {'artifact_id': 'plan', 'relative': 'plan.md', 'media_type': 'text/markdown', 'visibility': 'reader'},
            ],
            'edges': [{'source': 'availability', 'target': 'plan', 'artifact_id': 'availability'}],
        }
        configured = evoflow_sdk.evoflow_plan(self.db, self.project, {'spec': spec}, save=True)
        return workflow_tasks.prepare(self.db, self.project, template_id=configured['layout']['id'], managed_artifacts=True)

    def test_frozen_artifact_handoff_is_scoped_versioned_and_tamper_checked(self):
        flow = self.prepare()
        task_id = flow['settings']['task_ids']['availability']
        task = tasks.get(self.db, task_id)
        relative = task['output_contract']['required_files'][0]
        attempt = tasks.start(self.db, task_id, authority=tasks.CommandContext.ui(self.project))
        result, calls = self.execute_script(attempt['id'], [self.reply(
            self.call('project_artifact_write', {'path': relative, 'content': '{"available":true}'}, 'write'),
            self.call('workflow_submit_outputs', {'summary': 'Availability saved.'}, 'submit'),
        )])
        self.assertEqual(calls, 1)
        self.assertEqual(result['status'], 'awaiting_review', tasks.get_run(self.db, attempt['id']).get('error'))
        delivered = tasks.review(self.db, task_id, approved=True, authority=tasks.CommandContext.ui(self.project))
        frozen = next(item for item in delivered['outputs'] if item.get('artifact_id') == 'availability')
        self.assertEqual(frozen['relative'], relative)
        self.assertEqual(frozen['schema_version'], 2)
        self.assertEqual(frozen['task_run_id'], attempt['id'])
        self.assertNotEqual(Path(frozen['path']).name, Path(relative).name)
        consumer_id = flow['settings']['task_ids']['plan']
        consumer_run = tasks.start(self.db, consumer_id, authority=tasks.CommandContext.ui(self.project))
        handoff = consumer_run['input_snapshot']['handoffs'][0]
        self.assertEqual(handoff['artifact_id'], 'availability')
        self.assertEqual(handoff['port'], 'availability')
        self.assertEqual(handoff['path'], frozen['path'])
        self.assertEqual(handoff['task_run_id'], attempt['id'])
        consumer = tasks.get(self.db, consumer_id)
        reference = {'workflow_run_id': flow['id'], 'producer_node_id': 'availability', 'artifact_id': 'availability',
                     'delivery_id': delivered['accepted_delivery_id'], 'task_run_id': attempt['id'], 'content_hash': frozen['content_hash']}
        resolved = artifact_references.resolve(self.db, self.project, reference, consumer_task=consumer)
        self.assertEqual(resolved['content'], '{"available":true}')
        self.db.project_task_context = tasks.CommandContext.agent(self.project, consumer_id)
        with patch.object(workflow, 'stage_review', return_value={'ok': True}) as reviewer:
            workflow._tool_impl('draft_review', self.db, self.project, {'source_artifact': reference})
            reviewer.assert_called_once_with(self.db, self.project, '{"available":true}')
        with patch.object(workflow, 'stage_convert', return_value={'ok': True}) as converter:
            workflow._tool_impl('format_convert', self.db, self.project, {'source_artifact': reference, 'format': 'docx'})
            converter.assert_called_once_with(self.db, self.project, '{"available":true}', 'docx', 'paper')
        for name in ('draft_review', 'format_convert'):
            with self.assertRaisesRegex(ValueError, '不能猜稿'):
                workflow._tool_impl(name, self.db, self.project, {})
        del self.db.project_task_context
        with self.assertRaises(ValueError):
            artifact_references.resolve(self.db, self.project, {**reference, 'delivery_id': 'obsolete'}, consumer_task=consumer)
        with self.assertRaises(ValueError):
            artifact_references.resolve(self.db, self.project, {**reference, 'task_run_id': 'obsolete'}, consumer_task=consumer)
        with self.assertRaises(ValueError):
            artifact_references.resolve(self.db, self.project, {**reference, 'content_hash': 'obsolete'}, consumer_task=consumer)
        with self.assertRaises(ValueError):
            artifact_references.resolve(self.db, self.project, reference, consumer_task={**consumer, 'dependencies': []})
        with self.assertRaises(ValueError):
            artifact_references.resolve(self.db, self.project, reference, consumer_task={**consumer, 'output_contract': {}})
        Path(frozen['path']).write_text('{"available":false}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '内容已变化'):
            artifact_references.resolve(self.db, self.project, reference, consumer_task=consumer)
