# Orchestration Spec v1

把 `spec` 当作待编译的数据提案，不是 shell、权限委托或人工批准。先用 `plan(spec=..., auto_start=false)` 预览，再经确认用 `workflow_create(spec=..., auto_start=false)` 保存；后者即使不启动也会写入并绑定配置。

## 先读真实能力

调用 `platform(project=真实项目ID, action="workflow.schema")`。返回 `result` 保留兼容的 `stages/roles`，当前项目能力在 `result.capability_snapshot`：`version`、`project_id`、`tools`、`skills`、`executors`、`artifact_validators`、`artifact_media_types`。使用其中的真实 ID；`tools` 提供当前参数说明，`executors` 提供启用状态与工具范围。

快照仅供发现能力，不保证每个执行者都能使用列出的全部工具或 Skill；编译和运行仍按其实际绑定、停用设置与项目权限检查。无项目时不能据兼容角色名编造绑定。

## 最小提案示例

这是一个仅展示字段结构的单节点提案，不是默认拓扑；替换真实绑定、目标和产物后预览。任务若需要读取用户材料，应先按下节核对运行输入能力，不能假定示例含有输入。

```json
{
  "spec_version": 1,
  "name": "本次目标的可修改名称",
  "goal": "具体目标、交付范围与限制",
  "artifacts": [{
    "artifact_id": "result",
    "required_file": "最终产物/result.md",
    "media_type": "text/markdown",
    "schema_version": 1,
    "artifact_type": "user-defined-result",
    "visibility": "reader",
    "purpose": "用户所需的可核对结果",
    "consumers": []
  }],
  "nodes": [{
    "id": "produce",
    "label": "名称仅用于展示",
    "step": "task",
    "goal": "完成目标，保存声明的产物，明确依据与限制",
    "executor_binding_id": "替换为当前项目已启用的真实绑定ID",
    "output_artifacts": ["result"]
  }],
  "edges": [],
  "unresolved": []
}
```

## 节点、依赖和产物

- 节点基础字段：`id`、`label`、`goal`（或 `prompt`）、`step`、`executor_binding_id`、`output_artifacts`。`executor_role_id` 可描述角色，但不能代替真实绑定。可用 `tools`（或 `requested_tools`）与 `skills` 请求实际可用的范围，不能授予新权限。
- `review_required`、`manual_review_required` 受项目原有策略约束；真实用户必须操作的节点使用 `manual_execution`。不要关闭强制人工门禁。
- 每个产物有唯一生产者。消费者在产物上以 `consumers: [{"node_id":"实际下游ID", "port":"自选端口标识"}]` 声明；相应边使用 `source`、`target`、`artifact_id`，可附 `consumer_port`。源节点必须生产该产物，目标必须为声明的消费者。
- `port/consumer_port` 表示交接关系，不承诺 JSONPath、字段重命名、任意工具参数替换或跨格式适配。实际读取沿用运行时已交付文件及其版本校验，不从提示词猜稿源。
- 产物字段、media type 和校验器见 [产物合同](artifact-contracts.md)。只填写当前受支持字段，不把任意外部 schema、脚本或 URL 当作校验器。

## 输入与未支持功能

- 当前不要在 spec 中提交非空 `inputs`、`desired_artifacts`、`review_policies`、`export_requests` 或节点 `inputs`。这些内容没有可执行的通用绑定/策略/导出语义，会被拒绝或列为未解决；不要把“字段被解析”说成已可执行。
- 用户材料走现有运行入口的顶层 `inputs`（不在 `spec` 内）。已知资产引用使用 `{"asset_id":"项目已登记资产ID", "required":true}`；具体节点可用范围以当轮运行入口说明和实际准备结果为准。不能声称已经支持按节点端口自动映射材料。
- 若任务依赖尚未支持的输入绑定、格式生成或能力，添加 `unresolved`，例如 `{"code":"unsupported_input_binding", "message":"需要逐节点材料映射，当前未提供可执行绑定", "node_id":"可选真实节点ID", "capability":"可选说明"}`。不靠在 prompt 中塞路径来绕过此限制。
- 有 `unresolved` 时只能报告提案与缺口，不保存或启动。也可以先返回目标和未解决项而不捏造节点，等待真实配置后重新预览。
- 当前通用合同支持文本格式；图像、PDF、DOCX 等二进制不能只声明路径交付。即使已有导出工具，也须核对其实际源版本及产物接入，无法接入时诚实标为未解决。
- 新自编排不提交有效 spec 或显式步骤时，不回退示例 DAG。已有模板通过明确 ID 选择；旧 `steps/nodes/edges` 保持兼容，不按用户领域关键词代替目标设计。
