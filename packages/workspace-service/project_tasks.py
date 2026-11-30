"""Canonical project work, attempts, scope inheritance and delivery decisions."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
import shutil
import threading
import uuid

MODES = frozenset(("supervised", "full_access"))
TERMINAL = frozenset(("delivered", "cancelled"))
_lock = threading.RLock()
_TASK_JSON = ("inputs", "output_contract", "scope", "metadata", "dependencies")
_RUN_JSON = ("policy_snapshot", "input_snapshot", "executor_snapshot", "checkpoint", "output_snapshot")


@dataclass(frozen=True)
class CommandContext:
    project_id: str
    source: str
    actor_id: str = ""
    parent_task_id: str = ""

    @classmethod
    def ui(cls, project_id, actor_id="local-user"):
        return cls(str(project_id), "ui", str(actor_id))

    @classmethod
    def agent(cls, project_id, parent_task_id=""):
        return cls(str(project_id), "agent", "", str(parent_task_id))

    @classmethod
    def system(cls, project_id, parent_task_id=""):
        return cls(str(project_id), "system", "system", str(parent_task_id))


def _now():
    return datetime.now(timezone.utc).isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _id(prefix):
    return prefix + uuid.uuid4().hex


@contextmanager
def _atomic(db):
    nested = db.db.in_transaction
    name = "project_task_" + uuid.uuid4().hex
    db.db.execute("SAVEPOINT " + name if nested else "BEGIN IMMEDIATE")
    try:
        yield
        db.db.execute("RELEASE SAVEPOINT " + name) if nested else db.db.commit()
    except BaseException:
        if nested:
            db.db.execute("ROLLBACK TO SAVEPOINT " + name)
            db.db.execute("RELEASE SAVEPOINT " + name)
        else:
            db.db.rollback()
        raise


def _project(db, project_id):
    if not db.db.execute("SELECT 1 FROM research_tasks WHERE id=?", (project_id,)).fetchone():
        raise ValueError("请选择有效项目")


def _authority(authority, project_id, *, human=False):
    if not isinstance(authority, CommandContext) or authority.project_id != project_id or authority.source not in ("ui", "agent", "system"):
        raise ValueError("操作上下文不属于当前项目")
    if human and authority.source != "ui":
        raise ValueError("人工验收或模式升级必须来自用户操作")


def _decode(row, fields):
    value = dict(row)
    for field in fields:
        value[field] = json.loads(value[field] or ("[]" if field in ("inputs", "dependencies") else "{}"))
    return value


def _task(db, task_id):
    row = db.db.execute("SELECT * FROM project_tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise ValueError("项目任务不存在")
    value = _decode(row, _TASK_JSON)
    value["review_required"] = bool(value["review_required"])
    return value


def get_run(db, run_id):
    row = db.db.execute("SELECT * FROM project_task_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        raise ValueError("项目任务执行记录不存在")
    return _decode(row, _RUN_JSON)


def handoff(db, task_id, target_member_id, reason, *, authority):
    """Transfer the current task run to another authorized team member."""
    import project_bindings
    task = _task(db, task_id)
    _authority(authority, task['project_id'])
    if authority.parent_task_id and authority.parent_task_id != task_id:
        raise ValueError('只能转移当前 Agent 正在执行的任务')
    run = get_run(db, task['latest_run_id']) if task['latest_run_id'] else None
    if not run or run['status'] not in ('queued', 'running'):
        raise ValueError('当前任务没有可转移的运行')
    target_member_id = str(target_member_id or '').strip()
    reason = str(reason or '').strip()[:4000]
    if not target_member_id or not reason:
        raise ValueError('handoff 必须包含目标成员和转移原因')
    executor = project_bindings.resolve(db, task['project_id'], task['executor_binding_id'], member_id=task['member_id'])
    if not executor.get('team_id'):
        raise ValueError('只有团队任务支持 Agent 之间的控制权转移')
    if task['scope'].get('allowed_member_ids') is not None and target_member_id not in task['scope']['allowed_member_ids']:
        raise ValueError('目标成员不在当前任务授权范围内')
    target = project_bindings.resolve(db, task['project_id'], task['executor_binding_id'], member_id=target_member_id)
    if target['member_id'] == executor.get('member_id'):
        raise ValueError('目标成员必须不同于当前 Agent')
    handoff_id = 'ah-' + uuid.uuid4().hex
    context = {'goal': task['goal'], 'input': run['input_snapshot'], 'checkpoint': run['checkpoint'],
               'source_executor': run['executor_snapshot'], 'reason': reason}
    now = _now()
    with _lock, _atomic(db):
        db.db.execute('INSERT INTO agent_handoffs(id,task_id,source_run_id,source_member_id,target_member_id,reason,context_snapshot,created_at) VALUES (?,?,?,?,?,?,?,?)',
                      (handoff_id, task_id, run['id'], executor.get('member_id',''), target_member_id, reason, _json(context), now))
        checkpoint = {**run['checkpoint'], 'handoff_id': handoff_id, 'handoff_reason': reason, 'handoff_target_member_id': target_member_id}
        db.db.execute("UPDATE project_task_runs SET status='cancelled',checkpoint=?,error=?,ended_at=? WHERE id=? AND status IN ('queued','running')",
                      (_json(checkpoint), '控制权已转交给团队成员', now, run['id']))
        metadata = {**task['metadata'], '_handoff_context': context, '_handoff_id': handoff_id}
        db.db.execute("UPDATE project_tasks SET member_id=?,metadata=?,status='ready',version=version+1,updated_at=? WHERE id=?",
                      (target_member_id, _json(metadata), now, task_id))
        _event(db, task_id, 'handoff_requested', {'handoff_id': handoff_id, 'from_member_id': executor.get('member_id',''), 'target_member_id': target_member_id, 'reason': reason}, run['id'])
    target_run = start(db, task_id, authority=CommandContext.system(task['project_id'], authority.parent_task_id or task_id), request_key='handoff:' + handoff_id)
    with _atomic(db):
        db.db.execute('UPDATE agent_handoffs SET target_run_id=?,status=? WHERE id=?', (target_run['id'], 'running', handoff_id))
    return {'handoff_id': handoff_id, 'task_id': task_id, 'target_run_id': target_run['id'], 'target_member_id': target_member_id,
            'message': '控制权已转交，目标成员将从当前任务上下文继续。'}


def get(db, task_id, *, project_id=""):
    task = _task(db, task_id)
    if project_id and task["project_id"] != project_id:
        raise ValueError("任务不属于当前项目")
    if task.get("workflow_run_id") and task.get("workflow_node_id"):
        meta = task.get("metadata") or {}
        wn = meta.get("workflow_node") or {}
        if not wn.get("step_no") or not str(task.get("title", "")).startswith("Step "):
            try:
                import workflow_tasks
                layout = meta.get("layout_snapshot")
                if not layout:
                    row = db.db.execute("SELECT layout_snapshot FROM workflow_executions WHERE run_id=?", (task["workflow_run_id"],)).fetchone()
                    if row and row[0]:
                        layout = json.loads(row[0])
                if layout and isinstance(layout, dict):
                    step_map = workflow_tasks.compute_node_hierarchical_steps(layout.get("nodes", []), layout.get("edges", []))
                    step_info = step_map.get(task["workflow_node_id"])
                    if step_info:
                        new_meta = {**meta, "workflow_node": {"run_id": task["workflow_run_id"], "node_id": task["workflow_node_id"], **step_info}}
                        new_title = step_info["canonical_title"]
                        db.db.execute("UPDATE project_tasks SET title=?, metadata=? WHERE id=?", (new_title, json.dumps(new_meta, ensure_ascii=False), task_id))
                        db.db.execute("UPDATE chats SET title=? WHERE id=?", (new_title, 'execution-' + task_id))
                        db.db.commit()
                        task["title"] = new_title
                        task["metadata"] = new_meta
            except Exception:
                pass
    import execution_conversations
    task['chat_id']=execution_conversations.ensure(db,'task',task_id)
    task["latest_run"] = get_run(db, task["latest_run_id"]) if task["latest_run_id"] else None
    task["runs"] = [_decode(r, _RUN_JSON) for r in db.db.execute("SELECT * FROM project_task_runs WHERE task_id=? ORDER BY attempt", (task_id,))]
    task["deliveries"] = [_decode(r, ("input_versions", "output_versions", "policy_snapshot")) for r in db.db.execute("SELECT * FROM project_task_deliveries WHERE task_id=? ORDER BY rowid", (task_id,))]
    task["outputs"] = (task["latest_run"] or {}).get("output_snapshot", {}).get("files", [])
    task['output_revisions']=[dict(row) for row in db.db.execute('SELECT * FROM project_task_output_revisions WHERE task_id=? ORDER BY created_at,revision',(task_id,))]
    task["children"] = [_decode(r, _TASK_JSON) for r in db.db.execute("SELECT * FROM project_tasks WHERE parent_task_id=? ORDER BY created_at,id", (task_id,))]
    task["origins"] = [dict(r) for r in db.db.execute("SELECT * FROM project_task_origins WHERE task_id=?", (task_id,))]
    task["events"] = [_decode(r, ("data",)) for r in db.db.execute("SELECT * FROM project_task_events WHERE task_id=? ORDER BY rowid", (task_id,))]
    import workflow_node_workbench
    task['node_result'] = workflow_node_workbench.target(db, task, task.get('latest_run'))
    task['recovery'] = recovery_summary(task)
    return task


def public_view(task):
    """Keep model transcripts in durable checkpoints, out of UI polling payloads."""
    def inputs(value):
        return {**value, 'assets': [{k: v for k, v in asset.items() if k not in ('text', 'content', 'body')}
                                  for asset in value.get('assets', [])],
                'execution_context': {'node_config': value.get('execution_context', {}).get('node_config', {})}}
    def run_view(run):
        if not run:
            return run
        checkpoint = run.get('checkpoint', {})
        runtime_cfg = (run.get('executor_snapshot') or {}).get('runtime_config') or {}
        model_ident = runtime_cfg.get('model_identity') or {}
        return {**run, 'input_snapshot': inputs(run.get('input_snapshot', {})),
                'executor_snapshot': {**{k: v for k, v in run.get('executor_snapshot', {}).items()
                                      if k not in ('runtime_config', 'tools', 'skills')},
                                      'model_info': {
                                          'model_id': runtime_cfg.get('model_id') or model_ident.get('id', ''),
                                          'model': model_ident.get('model', ''),
                                          'model_source': runtime_cfg.get('model_source', ''),
                                          'model_policy': runtime_cfg.get('model_policy', 'fallback'),
                                      }},
                'checkpoint': {k: v for k, v in checkpoint.items()
                               if k in ('reply', 'phase', 'turn', 'output_revision', 'waiting_children', 'resumed_from', 'restart_approved', 'last_error_kind', 'last_error_code', 'model_switched_from')}}
    return {**task, 'metadata': {k: v for k, v in task.get('metadata', {}).items() if k != 'upstream_context'},
            'latest_run': run_view(task.get('latest_run')),
            'runs': [run_view(run) for run in task.get('runs', [])],
            'children': [public_view(child) for child in task.get('children', [])]}


def _has_execution_tables(db):
    conn = db.db if hasattr(db, "db") else db
    return conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('execution_conversations','execution_board_events')"
    ).fetchone()[0] == 2


def active_task_clause(db, alias="project_tasks"):
    """SQL predicate excluding soft-deleted tasks and tasks whose execution chat is trashed, archived, or purged."""
    deleted = f"COALESCE(json_extract({alias}.metadata,'$.deleted_at'),'')=''"
    if not _has_execution_tables(db):
        return deleted
    return (
        f"{deleted} AND NOT ("
        f"COALESCE({alias}.workflow_run_id,'')='' AND EXISTS ("
        f"SELECT 1 FROM execution_conversations x "
        f"LEFT JOIN chats c ON c.id=x.chat_id "
        f"WHERE x.kind='task' AND x.entity_id={alias}.id "
        f"AND ((c.id IS NOT NULL AND (c.deleted_at<>'' OR c.archived_at<>'')) "
        f"OR (c.id IS NULL AND EXISTS ("
        f"SELECT 1 FROM execution_board_events ev "
        f"WHERE ev.project_id={alias}.project_id AND ev.task_id=x.chat_id AND ev.kind='conversation_purge'"
        f")))))"
    )


def ensure_chat_active(db, task):
    if task.get("metadata", {}).get("deleted_at"):
        raise ValueError("任务已删除，请先恢复任务记录")
    if task.get("workflow_run_id") or not _has_execution_tables(db):
        return
    row = db.db.execute(
        "SELECT x.chat_id, c.id AS existing_chat, c.deleted_at, c.archived_at "
        "FROM execution_conversations x LEFT JOIN chats c ON c.id=x.chat_id "
        "WHERE x.kind='task' AND x.entity_id=?",
        (task["id"],),
    ).fetchone()
    if not row:
        return
    if row["existing_chat"]:
        if row["deleted_at"] or row["archived_at"]:
            raise ValueError("关联任务对话已归档或删除，请先恢复后再执行")
    elif db.db.execute(
        "SELECT 1 FROM execution_board_events WHERE project_id=? AND task_id=? AND kind='conversation_purge' LIMIT 1",
        (task["project_id"], row["chat_id"]),
    ).fetchone():
        raise ValueError("关联任务对话已永久删除，无法继续执行")


def list_tasks(db, project_id, *, workflow_run_id="", parent_task_id="", state=""):
    _project(db, project_id)
    sql, args = "SELECT id FROM project_tasks WHERE project_id=?", [project_id]
    if not workflow_run_id:
        sql += " AND " + active_task_clause(db, "project_tasks")
    for field, value in (("workflow_run_id", workflow_run_id), ("parent_task_id", parent_task_id), ("status", state)):
        if value:
            sql += " AND " + field + "=?"
            args.append(value)
    return [get(db, row["id"]) for row in db.db.execute(sql + " ORDER BY updated_at DESC,id", args).fetchall()]


def _event(db, task_id, kind, data=None, run_id=""):
    import execution_conversations
    execution_conversations.touch(db,'task',task_id)
    db.db.execute("INSERT INTO project_task_events VALUES (?,?,?,?,?,?)", (_id("pte-"), task_id, run_id, kind, _json(data or {}), _now()))
    import execution_board
    execution_board.task_event(db, task_id, kind, data, run_id)


def _adapter(name):
    import task_adapters
    return getattr(task_adapters, name, None)


def _notify(db, task_id, *, reconcile=False):
    task = get(db, task_id)
    function = _adapter("project")
    callbacks = [("legacy", lambda: function(task, db))] if function else []
    if task["workflow_run_id"] or any(o["kind"] == "schedule_run" for o in task["origins"]):
        import schedule_workflow
        callbacks.append(("schedule", lambda: (schedule_workflow.refresh_task if reconcile else schedule_workflow.task_changed)(db, task)))
    for name, callback in callbacks:
        previous = db.db.execute("SELECT kind FROM project_task_events WHERE task_id=? AND kind IN ('projection_error','projection_recovered') AND json_extract(data,'$.adapter')=? ORDER BY rowid DESC LIMIT 1", (task_id, name)).fetchone()
        failure = None
        for attempt in range(2):
            try:
                callback()
                if attempt or (previous and previous['kind'] == 'projection_error'):
                    with _atomic(db):
                        _event(db, task_id, 'projection_recovered', {'adapter': name}, task['latest_run_id'])
                failure = None
                break
            except Exception as exc:
                db.db.rollback()
                failure = exc
        if failure is not None:
            with _atomic(db):
                _event(db, task_id, "projection_error", {"adapter": name, "error": str(failure)[:2000]}, task["latest_run_id"])
    import execution_board
    with db.db:
        execution_board.refresh_plans(db, task_id)
    if task['metadata'].get('_team_orchestration') or task['metadata'].get('_team_worker'):
        import team_orchestration
        team_orchestration.changed(db, get(db, task_id))


def _wake_parent(db, task):
    if not task["parent_task_id"] or task["status"] != "delivered":
        return
    parent = get(db, task["parent_task_id"])
    run = parent["latest_run"]
    if parent["status"] != "blocked" or not run or not run["checkpoint"].get("waiting_children"):
        return
    if any(child["status"] != "delivered" for child in parent["children"]):
        return
    try:
        flow = None
        if parent["workflow_run_id"] and not parent["parent_task_id"]:
            import workflow_execution
            flow = workflow_execution.detail(db, parent["workflow_run_id"])
            if flow["status"] in ("cancelled", "succeeded"):
                return
        attempt = start(db, parent["id"], authority=CommandContext.system(parent["project_id"]), request_key="children:" + run["id"])
        if flow:
            workflow_execution._status(db, flow["id"], "queued")
            workflow_execution.kick(db.path, flow["id"])
        else:
            import project_task_execution
            project_task_execution.kick(db.path, attempt["id"])
    except Exception as exc:
        with _atomic(db):
            _event(db, parent["id"], "aggregation_blocked", {"error": str(exc)[:2000]}, run["id"])


def link_origin(db, task_id, kind, legacy_id, task_run_id=""):
    task = _task(db, task_id)
    existing = db.db.execute("SELECT task_id FROM project_task_origins WHERE kind=? AND legacy_id=?", (kind, legacy_id)).fetchone()
    if existing and existing["task_id"] != task_id:
        raise ValueError("旧记录已关联其他项目任务")
    with _lock, _atomic(db):
        db.db.execute("INSERT INTO project_task_origins VALUES (?,?,?,?) ON CONFLICT(kind,legacy_id) DO UPDATE SET task_run_id=excluded.task_run_id", (kind, legacy_id, task_id, task_run_id))
    if kind=='todo':
        with db.db:
            db.db.execute('INSERT OR IGNORE INTO plan_task_links VALUES (?,?,?)',(legacy_id,task_id,_now()))
    _notify(db, task["id"])
    return get(db, task_id)


def find_origin(db, kind, legacy_id):
    row = db.db.execute("SELECT task_id FROM project_task_origins WHERE kind=? AND legacy_id=?", (kind, legacy_id)).fetchone()
    return get(db, row["task_id"]) if row else None


def restore_attempt(db, task_id, legacy_node, *, output_snapshot=None, policy=None, origin_kind="workflow_node"):
    """Import saved history without models or invented human approvals.

    Returns the task. Unverifiable old outputs remain blocked with the old checkpoint.
    Callers compile task definitions first, then import nodes in dependency order.
    """
    import project_bindings
    task = _task(db, task_id)
    legacy_id = str(legacy_node["id"])
    old = find_origin(db, origin_kind, legacy_id)
    if old:
        if old["id"] != task_id:
            raise ValueError("历史执行已归属其他任务")
        return old
    if task["latest_run_id"]:
        raise ValueError("已有规范执行的任务不能替换为历史尝试")
    checkpoint = legacy_node.get("checkpoint") or {}
    if isinstance(checkpoint, str):
        checkpoint = json.loads(checkpoint)
    checkpoint = {**checkpoint, "legacy_imported": True, "legacy_node_id": legacy_id}
    if isinstance(checkpoint.get("agent"), dict):
        checkpoint = {**checkpoint, **checkpoint["agent"]}
    selected = project_bindings.resolve(db, task["project_id"], task["executor_binding_id"], member_id=task["member_id"])
    run_id = _id("ptr-")
    policy = {"autonomy_mode": (policy or {}).get("autonomy_mode", "supervised"), "source": "legacy", "actor_id": "", "review_required": task["review_required"]}
    if policy["autonomy_mode"] not in MODES:
        policy["autonomy_mode"] = "supervised"
    status = legacy_node.get("status", "interrupted")
    run_status = "interrupted" if status in ("running", "interrupted") else "queued" if status == "queued" else "cancelled" if status in ("cancelled", "canceled") else "failed" if status == "failed" else "succeeded"
    task_status = "queued" if run_status == "queued" else "cancelled" if run_status == "cancelled" else "failed" if run_status == "failed" else "blocked"
    error, output = str(legacy_node.get("error") or ""), {}
    try:
        inputs = _snapshot_inputs(db, task, run_id)
        if checkpoint.get("input"):
            inputs["execution_context"] = {**inputs["execution_context"], "upstream_context": checkpoint["input"]}
        if checkpoint.get("feedback"):
            inputs["feedback"] = checkpoint["feedback"]
    except ValueError as exc:
        inputs = {"goal": task["goal"], "assets": [], "dependencies": [], "execution_context": task["metadata"]}
        error = str(exc)
        task_status = "blocked"
    run = {"id": run_id, "task_id": task_id, "executor_snapshot": selected, "input_snapshot": inputs,
           "policy_snapshot": policy, "checkpoint": checkpoint, "output_snapshot": output}
    if run_status == "succeeded" and not error:
        try:
            capture = checkpoint.get("output") or {}
            supplied = output_snapshot or {}
            versions = supplied.get("files") or capture.get("file_versions") or []
            for item in versions:
                if not isinstance(item, dict) or not item.get("content_hash", item.get("sha256")) or not Path(item["path"]).is_file() or _hash(Path(item["path"])) != item.get("content_hash", item.get("sha256")):
                    raise ValueError("历史产物文件版本无法验证")
            if capture.get("files") and not versions:
                raise ValueError("历史产物缺少文件版本证据")
            if capture.get("valid") is False:
                raise ValueError("历史产物不完整")
            if status == "delivered" and not versions and not capture.get("fingerprint"):
                raise ValueError("历史交付缺少可验证的产物版本")
            if task["metadata"].get("stage") and capture.get("fingerprint"):
                import workflow_state
                current = workflow_state.capture(db, task["project_id"], task["metadata"]["stage"])
                if current.get("fingerprint") != capture["fingerprint"] or not current.get("valid"):
                    raise ValueError("历史阶段产物已变化")
            import project_task_execution
            frozen_capture = dict(capture)
            frozen_capture["files"] = [item["path"] for item in versions] if versions else capture.get("files", [])
            if supplied.get("content") is not None:
                frozen_capture["content"] = supplied["content"]
            output = project_task_execution._outputs(db, task, run, {"reply": checkpoint.get("reply", "")}, frozen_capture)
            run["output_snapshot"] = output
            checkpoint.setdefault("output", supplied or output)
            _validate_versions(db, task, run)
            task_status = "delivered" if status == "delivered" else "blocked" if status == "rejected" else "awaiting_review"
        except (ValueError, OSError, KeyError) as exc:
            task_status, error = "blocked", str(exc)
    with _lock, _atomic(db):
        db.db.execute("INSERT INTO project_task_runs(id,task_id,attempt,status,request_key,policy_snapshot,input_snapshot,executor_snapshot,checkpoint,output_snapshot,error,started_at,ended_at) VALUES (?,?,1,?,?,?,?,?,?,?,?,?,?)",
            (run_id, task_id, run_status, "legacy:" + legacy_id, _json(policy), _json(inputs), _json(selected), _json(checkpoint), _json(output), error,
             legacy_node.get("started_at") or _now(), legacy_node.get("ended_at") or ""))
        db.db.execute("UPDATE project_tasks SET status=?,latest_run_id=?,version=version+1,updated_at=? WHERE id=?", (task_status, run_id, _now(), task_id))
        db.db.execute("INSERT INTO project_task_origins VALUES (?,?,?,?)", (origin_kind, legacy_id, task_id, run_id))
        _event(db, task_id, "legacy_restored", {"legacy_id": legacy_id, "legacy_status": status, "error": error}, run_id)
        if task_status == "delivered":
            _decision(db, task, run, approved=True, source="legacy", actor_id="", feedback=checkpoint.get("feedback", ""), request_key="legacy:" + legacy_id)
        elif task_status == "blocked" and status == "rejected" and not error:
            _decision(db, task, run, approved=False, source="legacy", actor_id="", feedback=checkpoint.get("feedback", ""), request_key="legacy:" + legacy_id)
    _notify(db, task_id, reconcile=True)
    return get(db, task_id)


def _scope_binding(scope, binding_id, member_id=""):
    allowed = scope.get("allowed_binding_ids")
    if allowed is not None and binding_id not in allowed:
        raise ValueError("执行者超出当前任务或工作流允许的范围")
    members = scope.get("allowed_member_ids")
    if members is not None and member_id and member_id not in members:
        raise ValueError("执行成员超出当前节点允许的范围")


def _check_json_schema(schema):
    supported = {"type", "enum", "required", "properties", "additionalProperties", "items", "minItems", "minLength",
                 "$schema", "title", "description", "default", "examples"}
    if not isinstance(schema, dict) or set(schema) - supported:
        raise ValueError("JSON 产物约定包含当前不支持的校验规则")
    if schema.get("type") not in (None, "object", "array", "string", "number", "integer", "boolean", "null"):
        raise ValueError("JSON 产物约定类型无效")
    if schema.get("additionalProperties") not in (None, True, False):
        raise ValueError("additionalProperties 须为布尔值")
    for rule in (schema.get("properties") or {}).values():
        _check_json_schema(rule)
    if "items" in schema:
        _check_json_schema(schema["items"])


def create(db, spec, *, authority, request_key=""):
    import project_bindings
    project_id = str(spec.get("project_id") or authority.project_id)
    _authority(authority, project_id)
    _project(db, project_id)
    goal = str(spec.get("goal") or spec.get("title") or "").strip()
    if not goal or len(goal) > 100000:
        raise ValueError("请填写有效的任务目标")
    binding_id = str(spec.get("executor_binding_id") or "")
    if not binding_id:
        raise ValueError("请先选择项目执行者")
    inputs, contract = spec.get("inputs") or [], spec.get("output_contract") or {}
    if not isinstance(inputs, list) or not isinstance(contract, dict):
        raise ValueError("任务输入须为数组，输出约定须为对象")
    import artifact_quality
    artifact_quality.validate_rules(contract)
    if contract.get("json_schema") or contract.get("schema"):
        _check_json_schema(contract.get("json_schema") or contract["schema"])
    review_required = spec.get("review_required", True)
    if not isinstance(review_required, bool):
        raise ValueError("review_required 必须是布尔值")
    if not review_required and authority.source == "agent":
        raise ValueError("专家不能关闭人工核查；自动交付由已授权的执行模式决定")
    parent_id = str(spec.get("parent_task_id") or authority.parent_task_id or "")
    if authority.parent_task_id and parent_id != authority.parent_task_id:
        raise ValueError("子任务不能更换父任务")
    scope = dict(spec.get("scope") or {})
    flow, node = str(spec.get("workflow_run_id") or ""), str(spec.get("workflow_node_id") or "")
    parent = None
    if parent_id:
        parent = _task(db, parent_id)
        if parent["project_id"] != project_id:
            raise ValueError("父任务不属于当前项目")
        if parent["status"] in TERMINAL:
            raise ValueError("已结束的父任务不能派生新任务")
        inherited = parent["scope"]
        for field in ("allowed_binding_ids", "allowed_member_ids", "tools", "workflow_review_mode"):
            if field in inherited:
                if field in scope and inherited[field] is not None and (scope[field] is None or (field != "workflow_review_mode" and not set(scope[field]).issubset(inherited[field]))):
                    raise ValueError("子任务不能扩大父任务授权范围")
                scope.setdefault(field, inherited[field])
        if manual_review_required(parent, get_run(db, parent['latest_run_id']) if parent['latest_run_id'] else None):
            scope['manual_review_required'] = True
        if parent["workflow_run_id"]:
            if flow and flow != parent["workflow_run_id"]:
                raise ValueError("子任务不能切换工作流")
            flow = parent["workflow_run_id"]
            if node and node != parent["workflow_node_id"]:
                raise ValueError("子任务不能切换工作流节点")
            node = parent["workflow_node_id"]
    if "workflow_review_mode" in scope:
        rm = str(scope["workflow_review_mode"] or "")
        if authority.source == "agent":
            if parent and parent["scope"].get("workflow_review_mode") in project_bindings.WORKFLOW_REVIEW_MODES:
                scope["workflow_review_mode"] = parent["scope"]["workflow_review_mode"]
            else:
                scope.pop("workflow_review_mode", None)
        elif rm not in project_bindings.WORKFLOW_REVIEW_MODES:
            raise ValueError("workflow_review_mode 只能是 human_review 或 auto")
    if flow:
        if not parent_id and authority.source != "system":
            raise ValueError("工作流任务须由服务端解析当前实例范围")
        scope["kind"] = "workflow"
        if scope.get("allowed_binding_ids") is None:
            if authority.source != "system":
                raise ValueError("工作流任务须使用服务端解析的执行范围")
            scope["allowed_binding_ids"] = [binding_id]
    else:
        scope.setdefault("kind", "project")
    member_id = str(spec.get("member_id") or "")
    _scope_binding(scope, binding_id, member_id)
    executor = project_bindings.resolve(db, project_id, binding_id, member_id=member_id)
    if executor.get("team_id") and scope.get("allowed_member_ids") is not None and executor.get("member_id") not in scope["allowed_member_ids"]:
        raise ValueError("当前成员不在本节点执行范围内")
    dependencies = [str(x.get("task_id") if isinstance(x, dict) else x) for x in spec.get("dependencies") or []]
    for dependency in dependencies:
        if _task(db, dependency)["project_id"] != project_id:
            raise ValueError("依赖任务不属于当前项目")
    metadata = {k: v for k, v in (spec.get("metadata") or {}).items() if not k.startswith("_")}
    import team_orchestration
    team_orchestration.configure(db, executor, parent, scope, metadata)
    if metadata.get('_team_worker') and not scope.get('manual_review_required'):
        review_required = False
    if any(isinstance(item, dict) and item.get('allow_draft') for item in inputs):
        if authority.source != 'ui':
            raise ValueError('使用待审草稿须由用户明确选择')
        metadata['_draft_inputs_authorized'] = True
    clean = {"project_id": project_id, "title": str(spec.get("title") or goal[:100]), "goal": goal,
             "executor_binding_id": binding_id, "member_id": member_id, "inputs": inputs,
             "output_contract": contract, "review_required": review_required, "parent_task_id": parent_id,
             "workflow_run_id": flow, "workflow_node_id": node, "scope": scope, "metadata": metadata,
             "dependencies": list(dict.fromkeys(dependencies))}
    digest = _digest(clean)
    with _lock, _atomic(db):
        if parent_id and _task(db, parent_id)["status"] in TERMINAL:
            raise ValueError("已结束的父任务不能派生新任务")
        old = db.db.execute("SELECT id,request_digest FROM project_tasks WHERE project_id=? AND request_key=?", (project_id, request_key)).fetchone() if request_key else None
        if old:
            if old["request_digest"] != digest:
                raise ValueError("该请求标识已用于另一份任务")
            return get(db, old["id"])
        task_id, stamp = _id("pt-"), _now()
        values = {**clean, "id": task_id, "status": "ready", "version": 1, "latest_run_id": "", "accepted_delivery_id": "",
                  "request_key": request_key, "request_digest": digest, "created_at": stamp, "updated_at": stamp}
        for key in _TASK_JSON:
            values[key] = _json(values[key])
        fields = list(values)
        db.db.execute("INSERT INTO project_tasks(" + ",".join(fields) + ") VALUES(" + ",".join("?" for _ in fields) + ")", [values[f] for f in fields])
        _event(db, task_id, "created", {"source": authority.source})
    _notify(db, task_id)
    return get(db, task_id)


def _root(db, project_id, *, writable=False):
    import project_notes
    return project_notes.project_root(db, project_id, writable=writable).resolve()


def _hash(path):
    import asset_service
    return asset_service.sha256_file(path)


def _snapshot_inputs(db, task, run_id):
    import asset_service
    root = _root(db, task["project_id"], writable=True)
    folder = root / ".tasks" / task["id"] / run_id / "inputs"
    assets = []
    for index, raw in enumerate(task["inputs"]):
        item = {"asset_id": raw} if isinstance(raw, str) else dict(raw)
        asset_id, relative = str(item.get("asset_id") or ""), str(item.get("relative") or "")
        asset = asset_service.get(db, asset_id) if asset_id else None
        if asset_id and (not asset or asset["project_id"] != task["project_id"]):
            raise ValueError("输入资产不属于当前项目")
        if asset and asset_service.is_instruction_asset(asset):
            raise ValueError("指令资产不能作为研究资料输入")
        allow_draft = item.get('allow_draft') is True and task['metadata'].get('_draft_inputs_authorized') is True
        qualification = asset_service.require_input(db, asset, allow_draft=allow_draft) if asset else None
        if relative:
            if Path(relative).is_absolute() or PureWindowsPath(relative).drive:
                raise ValueError("输入文件须为项目相对路径")
            source = (root / relative).resolve()
        elif item.get("path"):
            source = Path(str(item["path"])).resolve()
            if not source.is_relative_to(root):
                raise ValueError("输入文件不存在或超出项目范围")
        elif asset and asset.get("storage") == "file":
            source = Path(asset["canonical_uri"]).resolve()
        elif asset:
            frozen = asset_service.virtual_snapshot(db, asset)
            digest = frozen['content_hash']
            if item.get("content_hash") and item["content_hash"] != digest:
                raise ValueError("输入资产版本已变化")
            assets.append({'asset_id': asset_id, **frozen, 'allow_draft': allow_draft, 'qualification': qualification})
            continue
        else:
            raise ValueError("输入须引用项目资产或相对文件")
        if not source.is_file() or (relative and not source.is_relative_to(root)):
            raise ValueError("输入文件不存在或超出项目范围")
        digest = _hash(source)
        if not asset:
            source_asset = db.db.execute('SELECT * FROM assets WHERE canonical_uri=? AND project_id=?', (str(source), task['project_id'])).fetchone()
            source_asset = dict(source_asset) if source_asset else {'id': '', 'project_id': task['project_id'],
                'canonical_uri': str(source), 'storage': 'file', 'status': 'active', 'content_hash': digest, 'metadata': '{}', 'kind': 'file'}
            qualification = asset_service.require_input(db, source_asset, allow_draft=allow_draft)
        expected = item.get("content_hash") or item.get("sha256") or (qualification or {}).get('expected_hash')
        if expected and expected != digest:
            raise ValueError("输入文件版本已变化，请重新准备任务")
        destination = folder / (str(index) + "-" + source.name)
        if not destination.resolve().is_relative_to(root):
            raise ValueError("任务输入目录超出项目范围")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        if _hash(destination) != digest:
            raise ValueError("复制输入时文件发生变化")
        assets.append({"asset_id": asset_id, "path": str(destination), "original_path": str(source),
                       "relative": source.relative_to(root).as_posix() if source.is_relative_to(root) else "", "content_hash": digest, "sha256": digest,
                       'allow_draft': allow_draft, 'qualification': qualification})
    dependencies = []
    for key in task["dependencies"]:
        dependency = get(db, key)
        if dependency["status"] != "delivered" or not dependency["accepted_delivery_id"]:
            raise ValueError("等待依赖任务交付：" + dependency["title"])
        dependencies.append({"task_id": key, "delivery_id": dependency["accepted_delivery_id"], "outputs": dependency["outputs"]})
    by_task = {item["task_id"]: item for item in dependencies}
    handoffs = []
    for binding in task["metadata"].get("handoffs", []):
        upstream = by_task[binding["task_id"]]
        wanted = str(binding["artifact"]).replace("\\", "/").strip("/")
        matches = []
        for file in upstream["outputs"]:
            rel = str(file.get("relative") or "").replace("\\", "/").strip("/")
            if not rel and file.get("original_path"):
                try:
                    rel = Path(file["original_path"]).resolve().relative_to(root).as_posix()
                except ValueError:
                    rel = ""
            if binding.get("artifact_id"):
                if (rel == wanted and file.get("artifact_id") == binding["artifact_id"] and
                        file.get("producer_node_id") == binding.get("source") and
                        file.get("schema_version") == binding.get("schema_version")):
                    matches.append(file)
            elif rel == wanted or file.get("name") == wanted or (rel and rel.endswith("/" + wanted)):
                matches.append(file)
        if len(matches) != 1:
            raise ValueError(f"上游节点 {binding['source']} 必须交付唯一的文件：{binding['artifact']}")
        output = matches[0]
        path = Path(output["path"]).resolve()
        digest = output.get("content_hash") or output.get("sha256")
        if not digest or not path.is_relative_to(root) or not path.is_file() or _hash(path) != digest:
            raise ValueError(f"交接文件已变化或不可读取：{binding['artifact']}")
        if binding.get("artifact_id") and output.get("delivery_id") not in (None, "", upstream["delivery_id"]):
            raise ValueError("产物交接的交付版本与已接受版本不一致")
        handoffs.append({**binding, "delivery_id": upstream["delivery_id"],
                         "task_run_id": output.get("task_run_id", ""), "path": str(path), "content_hash": digest})
    rejected = db.db.execute("SELECT feedback FROM project_task_deliveries WHERE task_id=? AND decision='rejected' ORDER BY rowid DESC LIMIT 1", (task["id"],)).fetchone()
    children = []
    for child in get(db, task["id"])["children"]:
        if child["status"] == "delivered":
            detail = get(db, child["id"])
            children.append({"task_id": child["id"], "delivery_id": child["accepted_delivery_id"], "outputs": detail["outputs"]})
    snapshot = {"goal": task["goal"], "assets": assets, "dependencies": dependencies, "handoffs": handoffs,
                "children": children, "feedback": task["metadata"].get("_return_feedback") or (rejected["feedback"] if rejected else ""),
                "execution_context": {k: v for k, v in task["metadata"].items() if not k.startswith("_")}}
    base_run_id = task["metadata"].get("_return_base_run")
    if base_run_id:
        base = get_run(db, base_run_id)
        if base["task_id"] != task["id"]:
            raise ValueError("返工基准不属于当前节点")
        revision = base["checkpoint"].get("output_revision", 0)
        snapshot.update(base_run_id=base_run_id, base_revision=revision, base_output={
            **base["output_snapshot"], "draft_authorization": {
                "source": "human_rework", "task_id": task["id"], "task_run_id": base_run_id, "output_revision": revision}})
    return snapshot


def _policy(db, task, authority, mode=None):
    import project_bindings
    if mode is not None and mode not in MODES:
        raise ValueError("未知的执行模式")
    parent_id = authority.parent_task_id or task["parent_task_id"]
    parent_mode = None
    parent_review = None
    if parent_id:
        parent = get(db, parent_id)
        if parent["latest_run"]:
            parent_policy = _effective_policy(parent, parent["latest_run"])
            parent_mode = parent_policy["autonomy_mode"]
            parent_review = parent_policy.get("workflow_review_mode")
        elif parent["scope"].get("workflow_review_mode") in project_bindings.WORKFLOW_REVIEW_MODES:
            parent_review = parent["scope"]["workflow_review_mode"]
    default = project_bindings.settings(db, task["project_id"]).get("autonomy_mode", "supervised")
    override = task["metadata"].get("_autonomy_override")
    review_override = task["metadata"].get("_review_override")
    previous = get_run(db, task["latest_run_id"])["policy_snapshot"] if task["latest_run_id"] else {}
    inherited = (override or {}).get("autonomy_mode") or parent_mode or previous.get("autonomy_mode") or default
    selected = mode or inherited
    if authority.source != "ui" and selected == "full_access" and inherited != "full_access":
        raise ValueError("专家不能自行升级为 Full access")
    workflow_review = (
        (review_override or {}).get("workflow_review_mode")
        or parent_review
        or task["scope"].get("workflow_review_mode")
        or previous.get("workflow_review_mode")
        or project_bindings.workflow_review_mode(db)
    )
    workflow_review = "auto" if workflow_review == "auto" else "human_review"
    source = "user" if mode and authority.source == "ui" else (override or {}).get("source") or ("parent" if parent_mode else previous.get("source") or "project")
    return {"autonomy_mode": selected, "source": source,
            "workflow_review_mode": workflow_review,
            "actor_id": authority.actor_id if authority.source == "ui" and (mode or override) else previous.get("actor_id", ""), "review_required": task["review_required"],
            'manual_review_required': manual_review_required(task)}


def _resume_identity(task, inputs, executor, *, allow_model_switch=False):
    assets = [{k: item.get(k) for k in ("asset_id", "content_hash", "relative")} for item in inputs.get("assets", [])]
    context = inputs.get("execution_context")
    if task.get('workflow_run_id') and isinstance(context, dict) and isinstance(context.get('upstream_context'), dict):
        upstream = dict(context['upstream_context'])
        if isinstance(upstream.get('history'), list):
            dependencies = set(task.get('dependencies') or [])
            upstream['history'] = [item for item in upstream['history']
                                   if not isinstance(item, dict) or not item.get('task_id') or item['task_id'] in dependencies]
        upstream.pop('memory', None)
        context = {**context, 'upstream_context': upstream}
    member = executor.get("member")
    if isinstance(member, dict):
        member = {k: member.get(k) for k in ("id", "task_id", "name", "role", "step", "prompt",
                                             "assistant_id", "model_id", "reasoning", "permission")
                  if k in member}
    runtime_config = executor.get("runtime_config")
    if isinstance(runtime_config, dict):
        if allow_model_switch:
            runtime_config = {k: v for k, v in runtime_config.items()
                              if k not in ("model_id", "model_identity", "model_source", "fallback_model_ids", "model_policy")}
        elif isinstance(runtime_config.get("model_identity"), dict):
            ident = {k: v for k, v in runtime_config["model_identity"].items() if k != "revision"}
            runtime_config = {**runtime_config, "model_identity": ident}
    return _digest({"goal": inputs.get("goal"), "assets": assets, "dependencies": inputs.get("dependencies"),
        "children": inputs.get("children"), "feedback": inputs.get("feedback"), "context": context,
        "assistant_id": executor.get("assistant_id"), "member": member, "tools": executor.get("tools"),
        "runtime_config": runtime_config, "scope": task["scope"]})


def recovery_summary(task):
    """Describe the saved boundary without exposing model messages or calling tools."""
    attempt = task.get('latest_run') or {}
    checkpoint = attempt.get('checkpoint') or {}
    phase = checkpoint.get('phase') or ''
    failed = task.get('status') in ('failed', 'interrupted', 'blocked')
    legacy_unknown = bool(checkpoint.get('legacy_imported') and phase in ('model', 'tools_ready') and
                          not attempt.get('executor_snapshot', {}).get('runtime_config'))
    reason = ''
    if not failed:
        reason = '当前节点无需恢复'
    elif legacy_unknown:
        reason = '旧检查点缺少模型与执行配置快照，无法验证安全续接；请核对后重新执行本节点'
    elif task.get('metadata', {}).get('node_config', {}).get('manual_execution'):
        reason = '请在节点工作台提交人工产物'
    elif checkpoint.get('waiting_children'):
        reason = '正在等待子任务交付'
    elif phase == 'tool':
        reason = '上次工具可能已产生结果，请先核对产物，再明确选择重新执行本节点'
    reusable = len(checkpoint.get('done_tools') or [])
    pending = len(checkpoint.get('pending_calls') or [])
    return {'can_continue': failed and not reason, 'can_restart': failed and (phase == 'tool' or legacy_unknown),
            'mode': 'restart' if legacy_unknown else 'checkpoint' if phase in ('model', 'tools_ready') else 'retry',
            'phase': phase, 'source_attempt_id': attempt.get('id', ''), 'attempt': attempt.get('attempt'),
            'saved_at': (checkpoint.get('monitoring') or {}).get('last_progress_at') or attempt.get('ended_at') or '',
            'reusable_calls': reusable, 'pending_calls': pending, 'reason': reason,
            'description': reason or (f'复用 {reusable} 次已保存调用，继续 {pending} 次待执行调用；模型响应会重新请求'
                                      if phase in ('model', 'tools_ready') else '尚无模型检查点，将从本节点起点重试，保留其他节点成果')}


def block_start(db, task_id, error, *, authority):
    """Record a rejected dispatch without inventing an execution attempt."""
    with _lock, _atomic(db):
        task = _task(db, task_id)
        _authority(authority, task["project_id"])
        if task["latest_run_id"] or task["status"] not in ("draft", "ready", "blocked"):
            return get(db, task_id)
        metadata = {**task["metadata"], "_start_error": str(error)[:5000]}
        if task["status"] == "blocked" and metadata == task["metadata"]:
            return get(db, task_id)
        db.db.execute("UPDATE project_tasks SET status='blocked',metadata=?,version=version+1,updated_at=? WHERE id=?",
                      (_json(metadata), _now(), task_id))
        _event(db, task_id, "start_blocked", {"error": metadata["_start_error"]})
    _notify(db, task_id)
    return get(db, task_id)


def switch_model(db, task_id, model_id="", *, authority, reasoning="", model_policy=""):
    """Bind or clear a task-level model override so a blocked/failed node can resume on another model."""
    import agent_settings
    task = _task(db, task_id)
    _authority(authority, task["project_id"])
    if task["status"] in ("running", "queued"):
        raise ValueError("任务正在执行或排队中，请先停止后再切换模型")
    if task["status"] in TERMINAL:
        raise ValueError("任务已结束，无法切换模型")
    model_id = str(model_id or "").strip()
    fields = {}
    if model_id:
        fields["model_id"] = model_id
    if reasoning:
        fields["reasoning"] = str(reasoning).strip()
    if model_policy:
        fields["model_policy"] = str(model_policy).strip()
    if fields:
        agent_settings.validate_runtime_fields(db, fields)
    with _lock, _atomic(db):
        current = _task(db, task_id)
        metadata = dict(current["metadata"])
        if fields:
            override = dict(metadata.get("_model_override") or {})
            override.update(fields)
            metadata["_model_override"] = override
        else:
            metadata.pop("_model_override", None)
        db.db.execute("UPDATE project_tasks SET metadata=?,version=version+1,updated_at=? WHERE id=?",
                      (_json(metadata), _now(), task_id))
        _event(db, task_id, "model_switched", {"model_id": model_id, "reasoning": reasoning, "model_policy": model_policy}, current.get("latest_run_id", ""))
    _notify(db, task_id)
    return get(db, task_id)


def start(db, task_id, *, authority, request_key="", autonomy_mode=None, restart=False, manual_submission=False, allow_model_switch=False, model_id=""):
    import project_bindings
    task = _task(db, task_id)
    ensure_chat_active(db, task)
    _authority(authority, task["project_id"])
    model_id = str(model_id or "").strip()
    if model_id:
        if not allow_model_switch and authority.source != "ui":
            raise ValueError("切换模型需要显式授权")
        allow_model_switch = True
        import agent_settings
        agent_settings.validate_runtime_fields(db, {"model_id": model_id})
        with _lock, _atomic(db):
            latest_task = _task(db, task_id)
            meta = dict(latest_task["metadata"])
            override = dict(meta.get("_model_override") or {})
            override["model_id"] = model_id
            meta["_model_override"] = override
            db.db.execute("UPDATE project_tasks SET metadata=?,updated_at=? WHERE id=?", (_json(meta), _now(), task_id))
        task = _task(db, task_id)
    if task["metadata"].get("node_config", {}).get("manual_execution") and not manual_submission:
        raise ValueError("该节点由人工完成，请在工作流运行页提交产物")
    import research_plans
    research_plans.check_dependencies(db, task_id)
    if restart and authority.source == "agent":
        raise ValueError("工具结果未确认时须由用户明确重启")
    if authority.parent_task_id and task["parent_task_id"] != authority.parent_task_id and task_id != authority.parent_task_id:
        raise ValueError("执行任务不属于当前父任务")
    with _lock, _atomic(db):
        if request_key:
            old = db.db.execute("SELECT id FROM project_task_runs WHERE task_id=? AND request_key=?", (task_id, request_key)).fetchone()
            if old:
                return get_run(db, old["id"])
        task = _task(db, task_id)
        if task["status"] == "delivered":
            raise ValueError("任务已交付，请新建任务处理新的要求")
        if task["status"] == "awaiting_review":
            raise ValueError("请先审查或退回当前产物")
        interrupted = get_run(db, task["latest_run_id"]) if task["latest_run_id"] else None
        phase = (interrupted or {}).get("checkpoint", {}).get("phase")
        if phase == "tool" and not restart:
            raise ValueError("工具结果未确认，请核查后明确重启当前节点")
        if interrupted and interrupted["status"] == "interrupted" and not restart:
            if (interrupted['checkpoint'].get('legacy_imported') and phase in ('model', 'tools_ready')
                    and not interrupted['executor_snapshot'].get('runtime_config')):
                raise ValueError('旧检查点缺少模型与执行配置快照，无法验证安全续接；请核对后重新执行本节点')
            _validate_versions(db, task, interrupted, outputs=False)
            if phase in ('model', 'tools_ready'):
                executor = project_bindings.resolve(db, task['project_id'], task['executor_binding_id'], member_id=task['member_id'])
                import agent_settings
                executor['runtime_config'] = agent_settings.freeze_model(db, agent_settings.runtime_config(
                    db, task['project_id'], executor['assistant_id'], executor.get('member') or None,
                    node=task['metadata'].get('node_config'), task=task))
                snapshot = _snapshot_inputs(db, task, _id('resume-check-'))
                if _resume_identity(task, snapshot, executor, allow_model_switch=allow_model_switch) != _resume_identity(
                        task, interrupted['input_snapshot'], interrupted['executor_snapshot'], allow_model_switch=allow_model_switch):
                    raise ValueError('输入或执行配置已变化，不能接续旧检查点；请核对后重新执行本节点')
            if allow_model_switch:
                interrupted_checkpoint = dict(interrupted["checkpoint"])
                interrupted_checkpoint["model_switched_from"] = (
                    (interrupted["executor_snapshot"].get("runtime_config") or {}).get("model_identity") or {}
                ).get("model", "")
                db.db.execute("UPDATE project_task_runs SET status='queued',error='',ended_at='',executor_snapshot=?,checkpoint=? WHERE id=?",
                              (_json(executor), _json(interrupted_checkpoint), interrupted["id"]))
            else:
                db.db.execute("UPDATE project_task_runs SET status='queued',error='',ended_at='' WHERE id=?", (interrupted["id"],))
            db.db.execute("UPDATE project_tasks SET status='queued',updated_at=? WHERE id=?", (_now(), task_id))
            _event(db, task_id, "resumed", {}, interrupted["id"])
            return get_run(db, interrupted["id"])
        if task["latest_run_id"] and get_run(db, task["latest_run_id"])["checkpoint"].get("waiting_children"):
            if any(child["status"] != "delivered" for child in get(db, task_id)["children"]):
                raise ValueError("请等待子任务交付后再汇总")
        active = db.db.execute("SELECT id FROM project_task_runs WHERE task_id=? AND status IN ('queued','running')", (task_id,)).fetchone()
        if active:
            return get_run(db, active["id"])
        executor = project_bindings.resolve(db, task["project_id"], task["executor_binding_id"], member_id=task["member_id"])
        import agent_settings
        config = agent_settings.runtime_config(db, task["project_id"], executor["assistant_id"], executor.get("member") or None,
                                             node=task["metadata"].get("node_config"), task=task)
        executor["runtime_config"] = agent_settings.freeze_model(db, config)
        _scope_binding(task["scope"], task["executor_binding_id"], executor.get("member_id", ""))
        policy = _policy(db, task, authority, autonomy_mode)
        run_id = _id("ptr-")
        snapshot = _snapshot_inputs(db, task, run_id)
        checkpoint = {"restart_approved": True} if restart else {}
        if interrupted and interrupted["status"] in ("failed", "interrupted") and phase in ("model", "tools_ready") and not restart:
            if _resume_identity(task, snapshot, executor, allow_model_switch=allow_model_switch) == _resume_identity(
                    task, interrupted["input_snapshot"], interrupted["executor_snapshot"], allow_model_switch=allow_model_switch):
                _validate_versions(db, task, interrupted, outputs=False)
                checkpoint = dict(interrupted["checkpoint"])
                origin = next((o for o in get(db, task_id)["origins"] if o["kind"] == "workflow_node" and o["task_run_id"] == interrupted["id"]), None)
                checkpoint["resumed_from"] = origin["legacy_id"] if origin else interrupted["id"]
                if allow_model_switch:
                    checkpoint["model_switched_from"] = (
                        (interrupted["executor_snapshot"].get("runtime_config") or {}).get("model_identity") or {}
                    ).get("model", "")
            else:
                raise ValueError('输入或执行配置已变化，不能接续旧检查点；请核对后重新执行本节点')
        row = db.db.execute("SELECT COALESCE(MAX(attempt),0)+1 AS attempt FROM project_task_runs WHERE task_id=?", (task_id,)).fetchone()
        db.db.execute("INSERT INTO project_task_runs(id,task_id,attempt,status,request_key,policy_snapshot,input_snapshot,executor_snapshot,checkpoint,started_at) VALUES (?,?,?,'queued',?,?,?,?,?,?)",
                      (run_id, task_id, row["attempt"], request_key or _id("request-"), _json(policy), _json(snapshot), _json(executor), _json(checkpoint), _now()))
        metadata = dict(task["metadata"])
        metadata.pop("_start_error", None)
        db.db.execute("UPDATE project_tasks SET status='queued',latest_run_id=?,metadata=?,version=version+1,updated_at=? WHERE id=?", (run_id, _json(metadata), _now(), task_id))
        _event(db, task_id, "queued", {"policy": policy}, run_id)
    _notify(db, task_id)
    return get_run(db, run_id)


def claim(db, run_id, worker_id="worker"):
    with _lock, _atomic(db):
        run = get_run(db, run_id)
        if run["status"] != "queued":
            return None
        if _task(db, run["task_id"])["status"] == "cancelled":
            return None
        worker = _task(db, run['task_id'])['metadata'].get('_team_worker')
        if worker:
            count = db.db.execute("SELECT COUNT(*) FROM project_task_runs r JOIN project_tasks t ON t.id=r.task_id WHERE r.status='running' AND json_extract(t.metadata,'$._team_worker.team_id')=?", (worker['team_id'],)).fetchone()[0]
            if count >= worker['max_parallel']:
                return None
        changed = db.db.execute("UPDATE project_task_runs SET status='running' WHERE id=? AND status='queued'", (run_id,))
        if not changed.rowcount:
            return None
        db.db.execute("UPDATE project_tasks SET status='running',version=version+1,updated_at=? WHERE id=?", (_now(), run["task_id"]))
        _event(db, run["task_id"], "running", {"worker": worker_id}, run_id)
    _notify(db, run["task_id"])
    return {"task": get(db, run["task_id"]), "run": get_run(db, run_id)}


def save_checkpoint(db, run_id, **values):
    run = get_run(db, run_id)
    checkpoint = {**run["checkpoint"], **values}
    db.db.execute("UPDATE project_task_runs SET checkpoint=? WHERE id=?", (_json(checkpoint), run_id))
    db.db.commit()
    return checkpoint


def _effective_policy(task, run):
    policy = dict(run["policy_snapshot"])
    policy.update(task["metadata"].get("_autonomy_override") or {})
    return policy


def manual_review_required(task, run=None):
    return bool((run or {}).get('checkpoint', {}).get('claim_audit', {}).get('requires_review') or
                task.get('scope', {}).get('manual_review_required') or
                task.get('metadata', {}).get('node_config', {}).get('manual_review_required') or
                (run or {}).get('policy_snapshot', {}).get('manual_review_required'))


def _validate_contract(contract, output):
    import artifact_quality
    artifact_quality.validate_rules(contract)
    content = output.get("content", output.get("reply", ""))
    text = content if isinstance(content, str) else _json(content)
    if len(text.strip()) < int(contract.get("min_chars") or 0):
        raise ValueError("任务产物未达到约定的最小内容长度")
    if contract.get("requires_evidence") and not any(eid in text for eid in output.get("evidence_ids") or []):
        raise ValueError("证据抽取尚缺可核验的全文证据，请获取全文、登记原文证据并在产物中引用证据 ID")
    for section in contract.get("sections") or []:
        label = section.get("title", "") if isinstance(section, dict) else str(section)
        if label and label not in text:
            raise ValueError("任务产物缺少约定章节：" + label)
    files = {item.get("relative"): item for item in output.get("files", [])}
    available = set(files)
    for item in contract.get("required_files") or []:
        relative = item.get("relative") or item.get("path") if isinstance(item, dict) else str(item)
        if relative not in available:
            raise ValueError("任务缺少约定文件：" + str(relative))
        path = Path(files[relative].get("path") or "")
        rule = (contract.get('file_rules') or {}).get(str(relative), {})
        bindings = [item for item in contract.get('artifact_bindings', []) if item['relative'] == relative]
        if path.suffix.lower() not in {".csv", ".json"} and not rule and not bindings:
            continue
        try:
            file_text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise ValueError("约定产物无法按 UTF-8 读取：" + str(relative)) from exc
        from project_artifacts import validate_text
        validate_text(str(relative), file_text)
        rules = {}
        for item in contract.get('artifact_bindings', []):
            if item['relative'] == relative:
                rules.update(item.get('file_rules', {}).get(relative, {}))
        rules.update(rule)
        import artifact_validation
        artifact_validation.validate(str(relative), file_text, rules, bindings)
    schema = contract.get("json_schema") or contract.get("schema")
    if contract.get("format") == "json" or contract.get("json") or schema:
        try:
            value = json.loads(text) if isinstance(content, str) else content
        except (TypeError, ValueError) as exc:
            raise ValueError("任务产物必须为有效 JSON") from exc
        if schema:
            _validate_json(value, schema)


def _validate_json(value, schema, path="$"):
    kinds = {"object": dict, "array": list, "string": str, "number": (int, float), "integer": int, "boolean": bool, "null": type(None)}
    kind = schema.get("type")
    if kind in kinds and (not isinstance(value, kinds[kind]) or kind in ("integer", "number") and isinstance(value, bool)):
        raise ValueError("JSON 产物类型不符：" + path)
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("JSON 产物取值不符：" + path)
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                raise ValueError("JSON 产物缺少字段：" + path + "." + key)
        for key, rule in (schema.get("properties") or {}).items():
            if key in value:
                _validate_json(value[key], rule, path + "." + key)
        if schema.get("additionalProperties") is False and set(value) - set(schema.get("properties") or {}):
            raise ValueError("JSON 产物包含未约定字段：" + path)
    if isinstance(value, list):
        if len(value) < int(schema.get("minItems") or 0):
            raise ValueError("JSON 产物条目不足：" + path)
        for index, item in enumerate(value):
            if schema.get("items"):
                _validate_json(item, schema["items"], path + "[" + str(index) + "]")
    if isinstance(value, str) and len(value) < int(schema.get("minLength") or 0):
        raise ValueError("JSON 产物字段过短：" + path)


def _validate_versions(db, task, run, *, outputs=True):
    import asset_service
    import project_bindings
    frozen = run["executor_snapshot"]
    current = project_bindings.resolve(db, task["project_id"], task["executor_binding_id"], member_id=frozen.get("member_id", ""))
    if current["assistant_id"] != frozen["assistant_id"]:
        raise ValueError("任务执行者配置已变化，请重新准备任务")
    if any(current.get(key,'') != frozen.get(key,'') for key in ('team_id','member_id')):
        raise ValueError('任务执行团队、成员或项目归属已变化，请重新准备任务')
    if (current.get("assistant") or {}).get("rules", "") != (frozen.get("assistant") or {}).get("rules", ""):
        raise ValueError("任务专家规则已变化，请重新准备任务")
    if frozen.get("runtime_config"):
        import agent_settings
        live = agent_settings.runtime_config(db, task["project_id"], current["assistant_id"], current.get("member") or None)
        if live["permission"] != frozen["runtime_config"]["permission"]:
            raise ValueError("任务工具权限配置已变化，请重新准备任务")
    granted = current.get("tools")
    if granted is not None and (frozen.get("tools") is None or not set(frozen["tools"]).issubset(granted)):
        raise ValueError("任务工具授权已收窄，请重新准备任务")
    for item in run["input_snapshot"].get("assets", []):
        if item.get("path"):
            path = Path(item["path"])
            if not path.is_file() or _hash(path) != item["content_hash"]:
                raise ValueError("任务输入快照已变化")
        elif item.get("asset_id"):
            asset = asset_service.get(db, item["asset_id"])
            if not asset or asset_service.virtual_snapshot(db, asset)['content_hash'] != item["content_hash"]:
                raise ValueError("任务输入资产版本已变化")
    for item in run['input_snapshot'].get('base_output', {}).get('files', []):
        path = Path(item.get('path', '')).resolve()
        digest = item.get('content_hash') or item.get('sha256')
        if not digest or not path.is_relative_to(_root(db, task['project_id'])) or not path.is_file() or _hash(path) != digest:
            raise ValueError('专家修改所用的基准产物快照已变化，请重新准备修改')
    for dependency in [*run["input_snapshot"].get("dependencies", []), *run["input_snapshot"].get("children", [])]:
        current = _task(db, dependency["task_id"])
        if current["status"] != "delivered" or current["accepted_delivery_id"] != dependency["delivery_id"]:
            raise ValueError("依赖任务交付版本已变化")
        for item in dependency.get("outputs", []):
            path = Path(item["path"])
            if not path.is_file() or _hash(path) != item.get("content_hash", item.get("sha256")):
                raise ValueError("依赖产物已变化")
    if outputs:
        files = run["output_snapshot"].get("files", [])
        if not files:
            raise ValueError("任务尚无实际产物")
        root = _root(db, task["project_id"])
        for item in files:
            path = Path(item["path"]).resolve()
            if not path.is_relative_to(root) or not path.is_file() or _hash(path) != item.get("content_hash", item.get("sha256")):
                raise ValueError("待验收产物已变化或超出项目范围")
        contract = dict(task["output_contract"])
        node = task.get("metadata", {}).get("node_config") or {}
        if node:
            import workflow_layout
            required = workflow_layout.required_outputs({**node, "output_contract": contract})
            if required:
                contract["required_files"] = required
        _validate_contract(contract, run["output_snapshot"])
        if contract.get("requires_evidence"):
            import research_reading
            ids = run["output_snapshot"]["evidence_ids"]
            for offset in range(0, len(ids), 12):
                research_reading.evidence(db, task["project_id"], ids[offset:offset + 12])
        if task.get("metadata", {}).get("stage") == "write" and not contract.get("required_files"):
            from lineage_draft import require_for_manuscript
            content = run["output_snapshot"].get("content") or ""
            require_for_manuscript(db, task["project_id"], content)
            for item in files:
                if Path(item.get("original_path") or item.get("name") or "").name == "正文.md":
                    require_for_manuscript(db, task["project_id"], Path(item["path"]).read_text(encoding="utf-8"))
        function = _adapter("validate")
        if function:
            function(db, task, run)


def _decision(db, task, run, *, approved, source, actor_id, feedback, request_key):
    if approved:
        import project_task_execution
        project_task_execution.validate_candidate_contract(db, task, run)
    decision_id = _id("ptd-")
    policy = _effective_policy(task, run)
    db.db.execute("INSERT INTO project_task_deliveries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
        decision_id, task["id"], run["id"], "approved" if approved else "rejected", source, actor_id,
        _json(run["input_snapshot"]), _json(run["output_snapshot"]), _json(policy), feedback, request_key, _now()))
    db.db.execute("UPDATE project_tasks SET status=?,accepted_delivery_id=?,version=version+1,updated_at=? WHERE id=? AND latest_run_id=?",
                  ("delivered" if approved else "blocked", decision_id if approved else "", _now(), task["id"], run["id"]))
    _event(db, task["id"], "delivered" if approved else "rejected", {"source": source, "delivery_id": decision_id, "feedback": feedback}, run["id"])


def complete(db, run_id, result):
    run = get_run(db, run_id)
    task = _task(db, run["task_id"])
    if run["status"] not in ("queued", "running") or task["status"] == "cancelled":
        return get(db, task["id"])
    output = result.get("output_snapshot", result.get("output", {}))
    checkpoint = {**run["checkpoint"], **result.get("checkpoint", {}), "reply": result.get("reply", "")}
    checkpoint.setdefault("output", output)
    import team_orchestration
    current_task = get(db, task['id'])
    waiting = any(child["status"] != "delivered" for child in current_task["children"]) or team_orchestration.needs_aggregation(current_task, run)
    checkpoint["waiting_children"] = waiting
    candidate = {**run, "output_snapshot": output, "checkpoint": checkpoint}
    _validate_versions(db, task, candidate, outputs=not (waiting and task['metadata'].get('_team_orchestration')))
    policy = _effective_policy(task, run)
    with _lock, _atomic(db):
        current = get_run(db, run_id)
        if current["status"] not in ("queued", "running") or _task(db, task["id"])["status"] == "cancelled":
            return get(db, task["id"])
        import team_orchestration
        waiting = bool(db.db.execute("SELECT 1 FROM project_tasks WHERE parent_task_id=? AND status<>'delivered' LIMIT 1", (task["id"],)).fetchone()) or team_orchestration.needs_aggregation(get(db, task['id']), run)
        checkpoint["waiting_children"] = waiting
        db.db.execute("UPDATE project_task_runs SET status='succeeded',checkpoint=?,output_snapshot=?,ended_at=? WHERE id=?", (_json(checkpoint), _json(output), _now(), run_id))
        db.db.execute("UPDATE project_tasks SET status=?,version=version+1,updated_at=? WHERE id=?", ("blocked" if waiting else "awaiting_review", _now(), task["id"]))
        import task_output_versions
        task_output_versions.remember(db, task, {**candidate, 'status': 'succeeded'}, commit=False)
        _event(db, task["id"], "waiting_children" if waiting else "output_ready", {}, run_id)
        evidence_hold = checkpoint.get("claim_audit", {}).get("requires_review", False)
        manual_exec = bool(task.get("scope", {}).get("manual_execution") or task.get("metadata", {}).get("node_config", {}).get("manual_execution"))
        auto_review = (policy.get("workflow_review_mode") == "auto" and not manual_exec
                       and not manual_review_required(task, candidate))
        if not waiting and (auto_review or (not evidence_hold and not manual_review_required(task, candidate) and (not task["review_required"] or policy["autonomy_mode"] == "full_access"))):
            feedback = "自动审查模式：存在证据核查提醒，已自动通过" if (auto_review and evidence_hold) else ""
            _decision(db, task, candidate, approved=True, source="policy", actor_id="", feedback=feedback, request_key="policy:" + run_id)
    _notify(db, task["id"])
    value = get(db, task["id"])
    _wake_parent(db, value)
    return value


def review(db, task_id, *, approved, feedback="", authority, request_key="", reviewed_run_id="",reviewed_output_version=None):
    task = _task(db, task_id)
    _authority(authority, task["project_id"], human=True)
    if not isinstance(approved, bool):
        raise ValueError("请明确选择通过或退回")
    feedback = str(feedback).strip()
    if not approved and not feedback:
        raise ValueError("退回时请填写修改意见")
    run = get_run(db, task["latest_run_id"]) if task["latest_run_id"] else None
    if reviewed_run_id and reviewed_run_id != (run or {}).get("id"):
        raise ValueError("任务已有新的运行，请打开当前产物后重新核查")
    revision=(run or {}).get('checkpoint',{}).get('output_revision',0)
    if (revision or reviewed_output_version is not None) and reviewed_output_version!=revision:
        raise ValueError('产物修订版本已变化，请重新查看当前产物后核查')
    request_key = request_key or ("human:" + (run or {}).get("id", "") + ":" + str(approved))
    old = db.db.execute("SELECT id FROM project_task_deliveries WHERE task_id=? AND request_key=?", (task_id, request_key)).fetchone()
    if old:
        return get(db, task_id)
    if task["status"] != "awaiting_review" or not run or run["status"] != "succeeded":
        raise ValueError("该任务当前不在待验收状态")
    if approved:
        if run["checkpoint"].get("claim_audit", {}).get("requires_review") and not feedback:
            raise ValueError("存在未通过的证据项，请填写人工复核依据后再确认")
        _validate_versions(db, task, run)
    with _lock, _atomic(db):
        current = _task(db, task_id)
        current_revision=get_run(db,run['id'])['checkpoint'].get('output_revision',0)
        if current_revision!=revision:raise ValueError('产物修订版本已变化，请重新查看后核查')
        if current["status"] != "awaiting_review" or current["latest_run_id"] != run["id"]:
            old = db.db.execute("SELECT id FROM project_task_deliveries WHERE task_id=? AND request_key=?", (task_id, request_key)).fetchone()
            if old:
                return get(db, task_id)
            raise ValueError("任务状态已变化，请刷新")
        _decision(db, current, run, approved=approved, source="human", actor_id=authority.actor_id, feedback=feedback, request_key=request_key)
    _notify(db, task_id)
    value = get(db, task_id)
    _wake_parent(db, value)
    return value


def rework(db, task_id, *, authority, base, instruction, request_key, selection=None, tool_args=None):
    """Reject a reviewed candidate and create its replacement in one transaction."""
    import project_task_execution
    instruction = str(instruction or '').strip()
    if not instruction or len(instruction) > 20000 or not request_key or len(request_key) > 200:
        raise ValueError('请填写修改要求并提供有效的请求标识')
    payload = {'base': base, 'instruction': instruction, 'selection': selection, 'tool_args': tool_args}
    digest = _digest(payload)
    with _lock:
        task = _task(db, task_id)
        _authority(authority, task['project_id'], human=True)
        old = db.db.execute('SELECT * FROM project_task_rework_requests WHERE task_id=? AND request_key=?', (task_id, request_key)).fetchone()
        if old:
            if old['request_digest'] != digest:
                raise ValueError('该请求标识已用于另一份修改要求')
            return get_run(db, old['new_run_id'])
        run = get_run(db, task['latest_run_id']) if task['latest_run_id'] else None
        if (not run or run['status'] != 'succeeded' or task['status'] not in ('awaiting_review', 'blocked') or
                base.get('task_run_id') != run['id'] or base.get('task_version') != task['version'] or
                base.get('output_revision') != run['checkpoint'].get('output_revision', 0) or
                base.get('output_digest') != _digest(run['output_snapshot'])):
            raise ValueError('节点产物或任务状态已变化，请重新打开当前结果后修改')
        if any(child['status'] != 'delivered' for child in get(db, task_id)['children']):
            raise ValueError('请先完成节点的派生任务')
        _validate_versions(db, task, run)
        run_id = _id('ptr-')
        snapshot = _snapshot_inputs(db, task, run_id)
        frozen_base = json.loads(_json(run['output_snapshot']))
        frozen_base['draft_authorization'] = {'source': 'human_rework', 'task_id': task_id,
                                               'task_run_id': run['id'], 'output_revision': base['output_revision']}
        folder = _root(db, task['project_id'], writable=True) / '.tasks' / task_id / run_id / 'inputs' / 'base'
        for index, item in enumerate(frozen_base.get('files', [])):
            source = Path(item['path'])
            folder.mkdir(parents=True, exist_ok=True)
            destination = folder / (str(index) + '-' + source.name)
            shutil.copyfile(source, destination)
            if _hash(destination) != item.get('content_hash', item.get('sha256')):
                raise ValueError('固定修改基准时产物发生变化')
            item.update(path=str(destination), original_path=str(source))
        snapshot.update(feedback=instruction, base_output=frozen_base, base_run_id=run['id'],
                        base_revision=base['output_revision'], selection=selection or {})
        context = snapshot['execution_context']
        if tool_args is not None:
            node = context.get('node_config') or {}
            if node.get('node_kind') != 'tool' or not isinstance(tool_args, dict) or len(_json(tool_args)) > 100000:
                raise ValueError('仅固定工具节点可修改有效的工具参数')
            node = {**node, 'tool_args': tool_args}
            project_task_execution.validate_fixed_tool(db, task['project_id'], node, run['executor_snapshot'])
            context['node_config'] = node
        import project_bindings
        import agent_settings
        rework_executor = dict(run['executor_snapshot'])
        try:
            fresh_exec = project_bindings.resolve(db, task['project_id'], task['executor_binding_id'], member_id=task.get('member_id', ''))
            fresh_cfg = agent_settings.runtime_config(
                db, task['project_id'], fresh_exec['assistant_id'], fresh_exec.get('member') or None,
                node=context.get('node_config'), task=task)
            fresh_exec['runtime_config'] = agent_settings.freeze_model(db, fresh_cfg)
            rework_executor = fresh_exec
        except (ValueError, KeyError):
            pass
        policy = {**_effective_policy(task, run), 'manual_review_required': True,
                  'source': 'user_rework', 'actor_id': authority.actor_id}
        with _atomic(db):
            current = _task(db, task_id)
            if current['version'] != task['version'] or current['latest_run_id'] != run['id']:
                raise ValueError('节点在准备修改时已更新，请保留要求并重新打开结果')
            if current['status'] == 'awaiting_review':
                _decision(db, current, run, approved=False, source='human', actor_id=authority.actor_id,
                          feedback=instruction, request_key='rework:' + request_key)
            attempt = db.db.execute('SELECT COALESCE(MAX(attempt),0)+1 FROM project_task_runs WHERE task_id=?', (task_id,)).fetchone()[0]
            db.db.execute("INSERT INTO project_task_runs(id,task_id,attempt,status,request_key,policy_snapshot,input_snapshot,executor_snapshot,checkpoint,started_at) VALUES (?,?,?,'queued',?,?,?,?,?,?)",
                          (run_id, task_id, attempt, 'rework:' + request_key, _json(policy), _json(snapshot),
                           _json(rework_executor), _json({'rework_of': run['id'], 'base_revision': base['output_revision']}), _now()))
            db.db.execute("UPDATE project_tasks SET status='queued',latest_run_id=?,accepted_delivery_id='',version=version+1,updated_at=? WHERE id=?",
                          (run_id, _now(), task_id))
            db.db.execute('INSERT INTO project_task_rework_requests VALUES (?,?,?,?,?,?,?)',
                          (task_id, request_key, digest, run['id'], base['output_revision'], run_id, _now()))
            _event(db, task_id, 'rework_queued', {'base_run_id': run['id'], 'base_revision': base['output_revision'], 'instruction': instruction}, run_id)
    _notify(db, task_id)
    return get_run(db, run_id)


def fail(db, run_id, error, *, cancelled=False):
    run = get_run(db, run_id)
    task = _task(db, run["task_id"])
    if task["status"] in TERMINAL or run["status"] not in ("queued", "running"):
        return get(db, task["id"])
    status = "cancelled" if cancelled else "failed"
    with _lock, _atomic(db):
        db.db.execute("UPDATE project_task_runs SET status=?,error=?,ended_at=? WHERE id=?", (status, str(error)[:5000], _now(), run_id))
        db.db.execute("UPDATE project_tasks SET status=?,version=version+1,updated_at=? WHERE id=? AND latest_run_id=?", (status, _now(), task["id"], run_id))
        _event(db, task["id"], status, {"error": str(error)}, run_id)
    _notify(db, task["id"])
    return get(db, task["id"])


def interrupt(db, run_id, reason="Service restarted; resume the saved attempt"):
    run = get_run(db, run_id)
    if run["status"] not in ("queued", "running"):
        return get(db, run["task_id"])
    with _lock, _atomic(db):
        db.db.execute("UPDATE project_task_runs SET status='interrupted',error=?,ended_at=? WHERE id=? AND status IN ('queued','running')", (reason, _now(), run_id))
        db.db.execute("UPDATE project_tasks SET status='blocked',updated_at=? WHERE id=? AND latest_run_id=? AND status IN ('queued','running')", (_now(), run["task_id"], run_id))
        _event(db, run["task_id"], "interrupted", {"reason": reason}, run_id)
    _notify(db, run["task_id"])
    return get(db, run["task_id"])


def cancel(db, task_id, *, authority):
    task = _task(db, task_id)
    _authority(authority, task["project_id"])
    if authority.parent_task_id and task_id != authority.parent_task_id and task["parent_task_id"] != authority.parent_task_id:
        raise ValueError("只能停止当前任务及其子任务")
    if task["status"] in TERMINAL:
        return get(db, task_id)
    with _lock, _atomic(db):
        db.db.execute("UPDATE project_tasks SET status='cancelled',version=version+1,updated_at=? WHERE id=?", (_now(), task_id))
        db.db.execute("UPDATE project_task_runs SET status='cancelled',error='用户停止任务',ended_at=? WHERE task_id=? AND status IN ('queued','running')", (_now(), task_id))
        _event(db, task_id, "cancelled", {"source": authority.source})
    try:
        import project_task_execution
        project_task_execution.request_cancel(task["latest_run_id"])
    except ImportError:
        pass
    for child in get(db, task_id)["children"]:
        cancel(db, child["id"], authority=CommandContext.system(task["project_id"], task_id))
    _notify(db, task_id)
    return get(db, task_id)


def set_mode(db, task_id, mode, *, authority):
    task = _task(db, task_id)
    _authority(authority, task["project_id"], human=True)
    if mode not in MODES:
        raise ValueError("未知的执行模式")
    metadata = {**task["metadata"], "_autonomy_override": {"autonomy_mode": mode, "source": "user", "actor_id": authority.actor_id}}
    with _lock, _atomic(db):
        db.db.execute("UPDATE project_tasks SET metadata=?,version=version+1,updated_at=? WHERE id=?", (_json(metadata), _now(), task_id))
        _event(db, task_id, "policy_changed", {"autonomy_mode": mode, "actor_id": authority.actor_id}, task["latest_run_id"])
    task = _task(db, task_id)
    if task["status"] == "awaiting_review" and mode == "full_access" and not manual_review_required(task, get_run(db, task['latest_run_id'])):
        run = get_run(db, task["latest_run_id"])
        _validate_versions(db, task, run)
        with _lock, _atomic(db):
            if _task(db, task_id)["status"] == "awaiting_review":
                _decision(db, task, run, approved=True, source="policy", actor_id="", feedback="", request_key="mode:" + run["id"])
    _notify(db, task_id)
    return get(db, task_id)


def set_review_mode(db, task_id, review_mode, *, authority):
    import project_bindings
    task = _task(db, task_id)
    _authority(authority, task["project_id"], human=True)
    if review_mode not in project_bindings.WORKFLOW_REVIEW_MODES:
        raise ValueError("workflow_review_mode 只能是 human_review 或 auto")
    metadata = {**task["metadata"], "_review_override": {"workflow_review_mode": review_mode, "source": "user", "actor_id": authority.actor_id}}
    with _lock, _atomic(db):
        db.db.execute("UPDATE project_tasks SET metadata=?,version=version+1,updated_at=? WHERE id=?", (_json(metadata), _now(), task_id))
        _event(db, task_id, "policy_changed", {"workflow_review_mode": review_mode, "actor_id": authority.actor_id}, task["latest_run_id"])
    task = _task(db, task_id)
    manual_exec = bool(task.get("scope", {}).get("manual_execution") or task.get("metadata", {}).get("node_config", {}).get("manual_execution"))
    if (task["status"] == "awaiting_review" and review_mode == "auto" and not manual_exec
            and task["latest_run_id"] and not manual_review_required(task, get_run(db, task["latest_run_id"]))):
        run = get_run(db, task["latest_run_id"])
        _validate_versions(db, task, run)
        evidence_hold = (run.get("checkpoint") or {}).get("claim_audit", {}).get("requires_review", False)
        feedback = "自动审查模式：存在证据核查提醒，已自动通过" if evidence_hold else ""
        with _lock, _atomic(db):
            if _task(db, task_id)["status"] == "awaiting_review":
                _decision(db, task, run, approved=True, source="policy", actor_id="", feedback=feedback, request_key="review_mode:" + run["id"])
    _notify(db, task_id)
    return get(db, task_id)
