"""Resolve explicitly declared, accepted workflow artifacts from frozen deliveries."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def _decode(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def resolve(db: Any, project_id: str, reference: dict, *, consumer_task: dict | None = None) -> dict:
    """Require run-local DAG dependency, explicit consumer contract and accepted immutable output."""
    if not isinstance(reference, dict):
        raise ValueError("source_artifact 必须是已交付产物引用对象")
    import project_tasks

    context = getattr(db, "project_task_context", None)
    if context and context.parent_task_id:
        if context.project_id != project_id:
            raise ValueError("消费者上下文不属于当前项目")
        consumer_task = project_tasks.get(db, context.parent_task_id, project_id=project_id)
    if reference.get("project_id", project_id) != project_id:
        raise ValueError("产物引用不属于当前项目")
    if reference.get("node_id") and reference.get("producer_node_id") and reference["node_id"] != reference["producer_node_id"]:
        raise ValueError("产物生产者引用不匹配")
    run_id = str(reference.get("workflow_run_id") or (consumer_task or {}).get("workflow_run_id") or "")
    artifact_id = str(reference.get("artifact_id") or "")
    node_id = str(reference.get("producer_node_id") or reference.get("node_id") or "")
    if not run_id or not artifact_id or not node_id:
        raise ValueError("显式产物引用需要 workflow_run_id、producer_node_id 和 artifact_id")
    execution = db.db.execute('SELECT r.project_id,e.layout_snapshot FROM workflow_executions e '
                              'JOIN workflow_runs r ON r.id=e.run_id WHERE e.run_id=?', (run_id,)).fetchone()
    if not execution or execution["project_id"] != project_id:
        raise ValueError("产物运行不属于当前项目")
    layout = _decode(execution["layout_snapshot"])
    nodes = {str(node.get("id")): node for node in layout.get("nodes", []) if isinstance(node, dict)}
    producer = nodes.get(node_id)
    if not producer:
        raise ValueError("产物生产者不在指定工作流运行中")

    bindings = [binding for binding in (producer.get("output_contract") or {}).get("artifact_bindings", [])
                if binding.get("artifact_id") == artifact_id and binding.get("producer_node_id") == node_id]
    if len(bindings) != 1:
        raise ValueError("找不到唯一的显式产物契约")
    binding = bindings[0]
    relative = binding.get("relative")
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ".." in relative.replace("\\", "/").split("/"):
        raise ValueError("产物契约必须使用精确项目内相对路径")
    for key in ("relative", "required_file"):
        if key in reference and reference[key] != relative:
            raise ValueError("产物引用的相对路径不匹配")
    if consumer_task:
        if consumer_task.get("project_id") != project_id or consumer_task.get("workflow_run_id") != run_id:
            raise ValueError("消费者任务与产物不属于同一项目工作流运行")
        consumer_id = str(consumer_task.get("workflow_node_id") or "")
        edges = [edge for edge in layout.get("edges", []) if edge.get("source") == node_id and edge.get("target") == consumer_id]
        dependencies = {str(item.get("task_id") if isinstance(item, dict) else item)
                       for item in consumer_task.get("dependencies", [])}
        source_task_row = db.db.execute("SELECT id FROM project_tasks WHERE project_id=? AND workflow_run_id=? AND workflow_node_id=?",
                                        (project_id, run_id, node_id)).fetchone()
        if not source_task_row or source_task_row["id"] not in dependencies or not edges:
            raise ValueError("消费者任务没有声明对该产物生产者的直接 DAG 依赖")
        consumers = (consumer_task.get("output_contract") or {}).get("artifact_consumers", [])
        matches = [item for item in consumers if item.get("artifact_id") == artifact_id
                   and item.get("producer_node_id") == node_id]
        if len(matches) != 1:
            raise ValueError("消费者任务的输入产物未在 artifact_consumers 中显式声明")
        edge_paths = {str(edge.get("artifact") or "") for edge in edges}
        if any(edge_paths) and binding.get("relative") not in edge_paths:
            raise ValueError("DAG 依赖边未引用指定产物路径")

    producer_row = db.db.execute("SELECT id FROM project_tasks WHERE project_id=? AND workflow_run_id=? AND workflow_node_id=?",
                                 (project_id, run_id, node_id)).fetchone()
    task = project_tasks.get(db, producer_row["id"], project_id=project_id) if producer_row else None
    if not task or task.get("status") != "delivered" or not task.get("accepted_delivery_id"):
        raise ValueError("指定产物尚未完成已接受交付")
    delivery = next((item for item in task.get("deliveries", [])
                     if item.get("id") == task["accepted_delivery_id"] and item.get("decision") == "approved"), None)
    if not delivery or delivery.get("task_run_id") != task.get("latest_run_id"):
        raise ValueError("指定产物没有匹配当前执行的已接受交付版本")
    frozen = delivery.get("output_versions") or {}
    frozen_versions = frozen.get("files", []) if isinstance(frozen, dict) else frozen
    files = [item for item in task.get("outputs", []) if item.get("relative") == binding.get("relative")]
    if len(files) != 1:
        raise ValueError("指定产物必须唯一对应已冻结交付文件")
    item = files[0]
    version = next((value for value in frozen_versions
                    if value.get("relative") == binding.get("relative")
                    and value.get("content_hash", value.get("sha256")) == item.get("content_hash", item.get("sha256"))), None)
    if not version:
        raise ValueError("产物文件不属于指定的已接受交付快照")
    for key, expected in (("workflow_run_id", run_id), ("producer_node_id", node_id),
                          ("artifact_id", artifact_id), ("schema_version", binding.get("schema_version")),
                          ("media_type", binding.get("media_type")), ("visibility", binding.get("visibility")),
                          ("task_run_id", task["latest_run_id"])):
        actual = item.get(key) or version.get(key)
        if expected not in (None, "") and actual != expected:
            raise ValueError("冻结产物元数据不匹配：" + key)
    for key, expected in (('delivery_id', task['accepted_delivery_id']), ('task_run_id', task['latest_run_id']),
                          ('schema_version', binding.get('schema_version'))):
        if key in reference and reference[key] != expected:
            raise ValueError('产物引用的交付版本已失效：' + key)
    expected_hash = reference.get("expected_hash") or reference.get("content_hash")
    digest = item.get("content_hash", item.get("sha256"))
    if expected_hash and expected_hash != digest:
        raise ValueError("产物引用的交付版本已失效")
    path = Path(item["path"]).resolve()
    root = db.base_dir(project_id)
    if not root or not path.is_relative_to(Path(root).resolve()) or not path.is_file():
        raise ValueError("已冻结产物不在项目范围或已丢失")
    if consumer_task:
        snapshot = (consumer_task.get('latest_run') or {}).get('input_snapshot', {})
        if snapshot:
            pinned = [handoff for handoff in snapshot.get('handoffs', [])
                      if handoff.get('artifact_id') == artifact_id and handoff.get('source') == node_id]
            if len(pinned) != 1 or any(pinned[0].get(key) != expected for key, expected in (
                    ('delivery_id', task['accepted_delivery_id']), ('task_run_id', task['latest_run_id']),
                    ('content_hash', digest), ('path', str(path)))):
                raise ValueError('消费者冻结的输入交付版本已失效')
    else:
        import asset_service
        asset_service.require_path_context(db, project_id, path)
    data = path.read_bytes()
    actual_hash = hashlib.sha256(data).hexdigest()
    if actual_hash != digest:
        raise ValueError("已冻结产物内容已变化")
    return {"path": str(path), "asset_id": item.get("asset_id"), "delivery_id": task["accepted_delivery_id"],
            "task_run_id": task["latest_run_id"], "producer_node_id": node_id, "artifact_id": artifact_id,
            "relative": binding["relative"], "schema_version": binding["schema_version"],
            "content_hash": actual_hash,
            "content": data.decode("utf-8-sig") if Path(path).suffix.lower() in {".md", ".txt", ".csv", ".json", ".bib", ".tex"} else None}
