# 产物合同

## 分离的三层验收

1. **结构**：文件存在、media type、受限 JSON schema、CSV/文本/BibTeX 规则与版本 hash。不能由此推得内容真实。
2. **模型辅助语义检查**：按声明的消费者和实际源文件审查逻辑、一致性或限制，单列为 supporting/internal 产物。不能替代同行评审。
3. **人工批准**：需要领域决策时由真实用户执行，保持项目已有核查策略与不可变记录。

## 身份、范围与校验

- `artifact_id` 是本次 DAG 内的稳定身份；`schema_version` 是正整数，不能将旧版本静默当成新版。
- `artifact_type` 描述业务语义，核心编译器不根据它触发特殊流程。
- `reader` 面向最终读者；`supporting` 是可提供用户的支持附件；`internal` 为过程交接/诊断。它们不是权限或互联网公开设置。
- 当前支持的 media type/后缀：`text/markdown=.md`、`text/plain=.txt`、`text/csv=.csv`、`application/json=.json`、`application/x-bibtex=.bib`、`text/bibliography=.bib`。其他格式当前不能直接纳入通用 spec 产物合同；即使存在生成工具，也不能只声明路径或把文本改后缀冒充交付，须将未接入能力列为 unresolved。
- JSON `schema` 是现有受限结构规则：`type, required, properties, additionalProperties, items, enum, minItems, minLength`。不把任意脚本或 URL schema 当作可信校验器。
- 校验器注册：`json_schema`（使用本产物 schema）以及 `text/csv/bibtex`（使用本产物 `file_rules`）。文本规则包含 min_chars，CSV 行数/列，BibTeX 条目/title/locator，需沿用显式配置而非自行猜测阈值。
- 多文件分别声明并由编译器合并成节点 `required_files/file_rules/artifact_bindings`，不是用顶层 JSON 规则冒充验证所有附件。

## 读者产物

只在用户目标有此要求时把交付正文与检索过程、审计报告、错误 ledger 分离。普通学术局限、数据限制、对结论的负责任的说明仍属于内容，不是应从正文清除的内部日志。

读者可见也不代表“投稿就绪”或“科学知识已认证”。数据不可得、引文冲突、未核验来源或工具失败要保留真实限制；不能为了通过删除问题记录，或擅自改动目标和范围。

## 来源映射

规划时声明消费 artifact 的节点 ID/port。核对运行返回的 `producer_node_id`、`artifact_id`、路径、schema 版本与内容哈希，不编造冻结引用；工具所需字段以当轮说明为准。排查或人工退回时按真实产物生产者定位，不按 `write/review` 名称或 A–E 等标签猜目标。沿用现有节点重试与核查入口，保留不受影响分支的交付；不要承诺自动语义修复或自动重跑受影响子图。
