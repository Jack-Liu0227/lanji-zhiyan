"""Compile explicit orchestration proposals into the existing DAG definition.

A proposal is data, never a grant of tools, executors or approval. Templates live
in skills; this module deliberately contains no research-domain topology.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import artifact_validation
import workflow_layout

COMPILER_VERSION = 1
_TOP_LEVEL = {"spec_version", "goal", "inputs", "desired_artifacts", "nodes", "artifacts", "edges",
              "review_policies", "export_requests", "unresolved", "name"}
_NODE_FIELDS = {"id", "label", "goal", "prompt", "step", "executor", "executor_role_id", "executor_binding_id",
                "assistant_id", "team_id", "member_id", "requested_tools", "tools", "skills", "inputs",
                "output_artifacts", "required_files", "output_contract", "review_required", "manual_review_required",
                "manual_execution", "node_kind", "tool_name", "tool_args", "workflow_template_id", "execution_mode"}
_EDGE_FIELDS = {"source", "target", "artifact_id", "artifact", "argument", "consumer_port"}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def _strings(value: Any, label: str, limit: int = 300) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit or any(not isinstance(x, str) or not x.strip() or len(x) > 200 for x in value):
        raise ValueError(label + "必须是有限文本数组")
    return list(dict.fromkeys(x.strip() for x in value))


def _issues(value: Any) -> list[dict]:
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("unresolved 必须是最多 100 项的问题数组")
    result = []
    for item in value:
        if isinstance(item, str):
            item = {"message": item}
        if not isinstance(item, dict) or set(item) - {"code", "message", "node_id", "capability"}:
            raise ValueError("unresolved 项只能包含 code、message、node_id、capability")
        message = item.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > 2000:
            raise ValueError("unresolved 项需要 1 至 2000 字符说明")
        result.append({"code": str(item.get("code") or "unresolved")[:120], "message": message.strip(),
                       **{key: str(item[key]) for key in ("node_id", "capability") if item.get(key)}})
    return result


def _unresolved_if_present(spec: dict, key: str, pending: list[dict]) -> None:
    value = spec.get(key)
    if value not in (None, [], {}):
        pending.append({"code": "unsupported_" + key, "message": f"当前编译器尚不支持 {key}；请先移除或等待运行时支持。"})


def validate_spec(spec: Any) -> dict:
    if not isinstance(spec, dict) or set(spec) - _TOP_LEVEL:
        raise ValueError("自编排规格包含未知字段")
    if type(spec.get("spec_version")) is not int or spec["spec_version"] != 1:
        raise ValueError("不支持的自编排规格版本")
    goal = spec.get("goal")
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 20000:
        raise ValueError("自编排目标必须为 1 至 20000 字符")
    goal = goal.strip()
    name_raw = spec.get("name")
    if name_raw is not None and (not isinstance(name_raw, str) or len(name_raw.strip()) > 120):
        raise ValueError("工作流名称必须是不超过 120 字符的文本")
    name = (name_raw or goal.splitlines()[0][:120]).strip()

    pending = _issues(spec.get("unresolved", []))
    # Runtime task creation currently consumes workflow edges, not proposal-level
    # asset IDs or policy/export hints. Never imply these were wired into execution.
    for key in ("inputs", "desired_artifacts", "review_policies", "export_requests"):
        _unresolved_if_present(spec, key, pending)
    definitions: dict[str, dict] = {}
    artifacts = spec.get("artifacts", [])
    if not isinstance(artifacts, list) or len(artifacts) > 300:
        raise ValueError("artifacts 必须是最多 300 项的数组")
    for raw in artifacts:
        item = artifact_validation.binding(raw, all_nodes=True)
        identity = item["artifact_id"]
        if identity in definitions:
            raise ValueError("产物 ID 重复：" + identity)
        definitions[identity] = item
    nodes_raw = spec.get("nodes")
    if not isinstance(nodes_raw, list) or not nodes_raw:
        pending.append({"code": "missing_nodes", "message": "尚未提供节点提案，不能回退到固定示例工作流。"})
        nodes_raw = []
    if len(nodes_raw) > 100:
        raise ValueError("自编排节点不能超过 100 个")

    nodes: list[dict] = []
    node_ids: set[str] = set()
    producers: dict[str, str] = {}
    artifact_by_producer: dict[str, list[dict]] = {}
    for index, raw in enumerate(nodes_raw):
        if not isinstance(raw, dict) or set(raw) - _NODE_FIELDS:
            raise ValueError("自编排节点必须是对象且不能包含未知配置")
        node_id = raw.get("id")
        if not isinstance(node_id, str) or not workflow_layout._ID.fullmatch(node_id) or node_id in node_ids:
            raise ValueError("节点 id 须唯一且仅包含字母、数字、下划线、点和横线")
        node_ids.add(node_id)
        label_raw = raw.get("label", node_id)
        if not isinstance(label_raw, str) or not label_raw.strip() or len(label_raw) > 120:
            raise ValueError("节点名称须为 1 至 120 字符")
        label = label_raw.strip()
        prompt_raw = raw.get("prompt", raw.get("goal", ""))
        if not isinstance(prompt_raw, str) or len(prompt_raw) > 20000:
            raise ValueError("节点目标必须是不超过 20000 字符的文本")
        prompt = prompt_raw.strip()
        executor = raw.get("executor", {})
        if not isinstance(executor, dict) or set(executor) - {"role_id", "binding_id", "assistant_id", "team_id", "member_id"}:
            raise ValueError("executor 只能包含已识别的角色或绑定")
        binding_id = raw.get("executor_binding_id") or executor.get("binding_id") or ""
        if not isinstance(binding_id, str) or len(binding_id) > 120:
            raise ValueError("executor_binding_id 无效")
        role = raw.get("executor_role_id") or executor.get("role_id") or node_id
        if not isinstance(role, str) or not workflow_layout._ID.fullmatch(role):
            raise ValueError("执行角色 ID 格式无效")
        kind = raw.get("node_kind", "executor")
        if kind not in ("executor", "tool", "workflow"):
            raise ValueError("节点类型须为 executor、tool 或 workflow")
        if kind == "executor" and not binding_id and not any(raw.get(key) or executor.get(key) for key in ("assistant_id", "team_id")):
            pending.append({"code": "missing_executor", "message": label + " 尚未绑定项目执行者，请从真实能力快照选择。", "node_id": node_id})
        if raw.get("inputs") not in (None, [], {}):
            pending.append({"code": "unsupported_node_inputs", "message": label + " 声明了尚未接入运行时的 node.inputs。", "node_id": node_id})
        requested_tools = _strings(raw.get("requested_tools") if "requested_tools" in raw else raw.get("tools"), "节点工具")
        requested_skills = _strings(raw.get("skills"), "节点技能")
        output_ids = raw.get("output_artifacts", [])
        if not isinstance(output_ids, list) or len(output_ids) > 300 or any(not isinstance(x, str) or not x for x in output_ids):
            raise ValueError("output_artifacts 必须是产物 ID 数组")
        if len(output_ids) != len(set(output_ids)):
            raise ValueError("同一节点不能重复声明同一产物")
        output_contract = raw.get("output_contract", {})
        if not isinstance(output_contract, dict) or set(output_contract) - {"required_files", "file_rules", "requires_evidence"}:
            raise ValueError("节点 output_contract 包含不支持的字段")
        if "requires_evidence" in output_contract and type(output_contract["requires_evidence"]) is not bool:
            raise ValueError("requires_evidence 必须是布尔值")
        produced = []
        for identity in output_ids:
            item = definitions.get(identity)
            if item is None:
                raise ValueError("节点引用了未声明的产物：" + identity)
            if identity in producers:
                raise ValueError("同一产物存在多个生产者：" + identity)
            producers[identity] = node_id
            produced.append(item)
        contract = dict(output_contract)
        required = raw.get("required_files", [])
        if not isinstance(required, list) or any(not isinstance(path, str) for path in required):
            raise ValueError("required_files 必须是路径数组")
        contract_required = contract.get('required_files', [])
        if not isinstance(contract_required, list) or any(not isinstance(path, str) for path in contract_required):
            raise ValueError('output_contract.required_files 必须是路径数组')
        required = list(dict.fromkeys([*required, *contract_required, *(item["relative"] for item in produced)]))
        required = [artifact_validation.relative_path(path) for path in required]
        file_rules_raw = contract.get('file_rules', {})
        if not isinstance(file_rules_raw, dict):
            raise ValueError('file_rules 必须是路径到规则对象的映射')
        file_rules = dict(file_rules_raw)
        if any(not isinstance(path, str) or not isinstance(rule, dict) for path, rule in file_rules.items()):
            raise ValueError("file_rules 必须是路径到规则对象的映射")
        for item in produced:
            rules = item.get("file_rules", {}).get(item["relative"], {})
            if item["relative"] in file_rules and file_rules[item["relative"]] != rules and rules:
                raise ValueError("产物与节点声明了相互冲突的校验规则：" + item["relative"])
            if rules:
                file_rules[item["relative"]] = rules
        bindings = [{**item, "producer_node_id": node_id} for item in produced]
        if required:
            contract.update(required_files=required, file_rules=file_rules, artifact_bindings=bindings,
                            orchestration={"spec_version": 1, "compiler_version": COMPILER_VERSION})
        elif file_rules:
            contract["file_rules"] = file_rules
        if not required:
            pending.append({"code": "missing_artifact", "message": label + " 尚未声明可验收产物。", "node_id": node_id})
        if "review_required" in raw and type(raw["review_required"]) is not bool:
            raise ValueError("review_required 必须是布尔值")
        if "manual_review_required" in raw and type(raw["manual_review_required"]) is not bool:
            raise ValueError("manual_review_required 必须是布尔值")
        node = {"id": node_id, "step": raw.get("step", "task"), "label": label, "prompt": prompt,
                "executor_role_id": role, "output_contract": contract,
                "review_required": raw.get("review_required", True),
                "manual_review_required": raw.get("manual_review_required", False),
                "inputs": []}
        for key in ("assistant_id", "team_id", "member_id", "manual_execution", "node_kind", "tool_name",
                    "tool_args", "workflow_template_id", "execution_mode"):
            if key in raw:
                node[key] = raw[key]
        if binding_id:
            node["executor_binding_id"] = binding_id
        if "tools" in raw or "requested_tools" in raw:
            node["tools"] = requested_tools
        if "skills" in raw:
            node["skills"] = requested_skills
        nodes.append(node)
        artifact_by_producer[node_id] = produced

    owners = {}
    for node in nodes:
        for path in node['output_contract'].get('required_files', []):
            key = path.casefold()
            if key in owners:
                raise ValueError('产物路径存在 Windows 大小写或多生产者冲突：' + path)
            owners[key] = node['id']
    for identity, item in definitions.items():
        if item.get('producer_node_id') and item['producer_node_id'] != producers.get(identity):
            raise ValueError('产物声明的生产者与节点输出不一致：' + identity)
        for consumer in item["consumers"]:
            if consumer["node_id"] not in node_ids:
                raise ValueError("产物消费者引用不存在的节点：" + identity)
        if identity not in producers:
            pending.append({"code": "missing_producer", "message": "产物 " + identity + " 没有唯一生产者。", "capability": identity})

    edges_raw = spec.get("edges", [])
    if not isinstance(edges_raw, list) or len(edges_raw) > 1000:
        raise ValueError("edges 必须是最多 1000 项的数组")
    edge_pairs: set[tuple[str, str]] = set()
    artifact_edges: set[tuple[str, str]] = set()
    edges = []
    for raw in edges_raw:
        if not isinstance(raw, dict) or set(raw) - _EDGE_FIELDS:
            raise ValueError("自编排边包含未知字段")
        source, target = raw.get("source"), raw.get("target")
        if source not in node_ids or target not in node_ids or source == target:
            raise ValueError("连线必须连接两个存在且不同的节点")
        if (source, target) in edge_pairs:
            raise ValueError("同一对节点不能重复连线")
        edge_pairs.add((source, target))
        identity = raw.get("artifact_id")
        path = raw.get("artifact")
        if identity is not None and (not isinstance(identity, str) or identity not in definitions):
            raise ValueError("边引用了未声明的 artifact_id")
        produced = next((item for item in artifact_by_producer.get(source, [])
                         if item["artifact_id"] == identity), None) if identity else None
        if identity and (not produced or producers.get(identity) != source):
            raise ValueError("边的来源必须是指定产物的唯一生产者")
        if identity:
            consumer = next((consumer for consumer in produced["consumers"] if consumer["node_id"] == target), None)
            if consumer is None:
                raise ValueError("产物必须声明此下游消费者")
            if raw.get("consumer_port") not in (None, "", consumer["port"]):
                raise ValueError("边 consumer_port 必须与产物消费者声明的 port 一致")
            if path is not None and path != produced["relative"]:
                raise ValueError("边的 artifact 路径与产物定义不一致")
            if (identity, target) in artifact_edges:
                raise ValueError("同一产物不能重复连到同一消费者")
            artifact_edges.add((identity, target))
            artifact = produced["relative"]
        else:
            if path:
                raise ValueError("产物交接边必须使用 artifact_id，不能只用自由路径")
            artifact = ""
        edge = {"source": source, "target": target}
        if artifact:
            edge["artifact"] = artifact
        if raw.get("argument"):
            edge["argument"] = raw["argument"]
        consumer_port = raw.get("consumer_port") or (consumer["port"] if identity else "")
        if consumer_port:
            edge["consumer_port"] = consumer_port
        edges.append(edge)

    for identity, item in definitions.items():
        for consumer in item["consumers"]:
            if (identity, consumer["node_id"]) not in artifact_edges:
                raise ValueError("产物消费者声明必须对应一条 artifact_id 边：" + identity)
    definition = workflow_layout.validate_definition({"nodes": nodes, "edges": edges}) if nodes else {"nodes": [], "edges": [], "order": []}
    # Consumer references live on the consuming node. Runtime can enrich these
    # stable IDs/ports with frozen path and schema metadata after path binding.
    for node in definition["nodes"]:
        consumed = []
        for identity, artifact in definitions.items():
            for consumer in artifact["consumers"]:
                if consumer["node_id"] == node["id"]:
                    consumed.append({"artifact_id": identity, "producer_node_id": producers.get(identity, ""),
                                     "port": consumer["port"]})
        if consumed:
            node["output_contract"]["artifact_consumers"] = consumed
    if not definition["order"]:
        pending.append({"code": "missing_dag", "message": "尚未形成可编译的 DAG。"})
    return {"spec_version": 1, "compiler_version": COMPILER_VERSION, "name": name, "description": goal,
            **definition, "unresolved": pending, "spec_hash": digest(spec)}


def compile_proposal(spec: Any, *, db: Any = None, project_id: str = "") -> dict:
    result = validate_spec(copy.deepcopy(spec))
    if db is not None and not result["unresolved"]:
        available = snapshot(db, project_id)
        result['capability_hash'] = digest(available)
        for node in result["nodes"]:
            _resolve_capabilities(node, available, db=db, project_id=project_id)
            if node.get('node_kind') == 'tool':
                import project_bindings
                import project_task_execution
                actor = project_bindings.resolve(db, project_id, node['executor_binding_id'],
                                                  member_id=node.get('member_id', ''), materialize=False)
                arguments = [edge['argument'] for edge in result['edges']
                             if edge['target'] == node['id'] and edge.get('argument')]
                project_task_execution.validate_fixed_tool(db, project_id, node, actor,
                                                            bound_arguments=arguments)
            elif node.get('node_kind') == 'workflow':
                result['unresolved'].append({'code': 'unsupported_subworkflow_artifacts', 'node_id': node['id'],
                    'message': '显式产物规格的子工作流边界映射尚未接通；请展开节点后重新编译。'})
    for node in result['nodes']:
        metadata = node.get('output_contract', {}).get('orchestration')
        if metadata:
            metadata['spec_hash'] = result['spec_hash']
            if result.get('capability_hash'):
                metadata['capability_hash'] = result['capability_hash']
    return result


def _resolve_capabilities(node: dict, available: dict, *, db: Any, project_id: str) -> None:
    import capabilities
    import project_bindings
    executor = next((item for item in available["executors"]
                     if item["id"] == node.get("executor_binding_id") and item["enabled"]), None)
    if not executor:
        raise ValueError("节点执行者必须来自当前项目已启用的真实绑定：" + node["label"])
    actor = project_bindings.resolve(db, project_id, executor["id"], member_id=node.get("member_id", ""), materialize=False)
    assistant_id = actor["assistant_id"]
    requested_tools = node.get("tools")
    available_tools = {item["id"] for item in available["tools"]
                       if capabilities.enabled(db, assistant_id, "tool", item["id"])}
    if requested_tools is not None:
        missing = [name for name in requested_tools if name not in available_tools]
        if missing:
            raise ValueError("节点使用了执行者不可用或未启用的工具：" + "、".join(missing))
        granted = actor["tools"]
        node["tools"] = requested_tools if granted is None else [name for name in requested_tools if name in set(granted)]
        denied = sorted(set(requested_tools) - set(node["tools"]))
        if denied:
            raise ValueError("节点请求超出项目执行者工具授权：" + "、".join(denied))
    known_skills = {item["id"]: item for item in available["skills"]}
    for name in node.get("skills") or []:
        skill = known_skills.get(name)
        if not skill or not capabilities.enabled(db, assistant_id, "skill", name, item_scope=skill.get("scope", "")):
            raise ValueError("节点 Skill 不存在或执行者未启用：" + name)


def snapshot(db: Any, project_id: str, assistant_id: str = "") -> dict:
    import capabilities
    import project_bindings
    project_dir = str(db.base_dir(project_id) or "")
    tools = capabilities.list_tools(db)
    skills = capabilities.list_skills(project_dir)
    if assistant_id:
        tools = [item for item in tools if capabilities.enabled(db, assistant_id, "tool", item["id"])]
        skills = [item for item in skills if capabilities.enabled(db, assistant_id, "skill", item["id"], item_scope=item.get("scope", ""))]
    bindings = project_bindings.list_bindings(db, project_id)
    return {"version": 1, "project_id": project_id,
            "tools": [{"id": item["id"], "description": item["description"], "parameters": item["parameters"]} for item in tools],
            "skills": [{key: item[key] for key in ("id", "name", "description", "scope")} for item in skills],
            "executors": [{key: item.get(key) for key in ("id", "kind", "target_id", "name", "enabled", "tools")} for item in bindings],
            "artifact_validators": ["json_schema", "text", "csv", "bibtex"],
            "artifact_media_types": sorted(artifact_validation._MEDIA_TYPES)}
