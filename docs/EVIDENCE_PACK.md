# 审核证据包（Beta 冲刺新增）

## 它解决什么问题

一张报销单的审核证据原本散落在多个页面和表里：

- 规则命中在 `expense_rule_hits`；
- AI 结论/制度引用/降级信息在 `ai_review_logs`；
- 节点耗时/token 在 `workflow_runs` / `workflow_steps`；
- ReAct 核查在 `agent_investigations`；
- 审批与结算在 `approvals` / `expense_settlements`；
- 凭证识别在 `document_extractions`。

审批人、财务或审计需要逐页翻，同事之间也不便传递“这个结论依据什么”。本功能把这些证据收成一份可下载、可归档的文件。

## 接口

```http
GET /api/v1/agent/review/{expense_id}/evidence-pack?format=md
GET /api/v1/agent/review/{expense_id}/evidence-pack?format=json
```

- `format=md`（默认）：Markdown 文档，前端按钮下载；
- `format=json`：结构化 JSON，便于后续审计/集成；
- 响应头带 `Content-Disposition: attachment; filename="evidence-{expense_no}.{md|json}"` 与 `X-Evidence-Pack-Version`。

## 权限

与 AI 预审轨迹一致：

- 单据提交人本人；
- 有审批资格的人（部门经理/财务/老板）；
- 有 `view_all` 权限的人（财务/老板/admin）。

无权限返回 403，单据不存在返回 404。接口只读，不触发模型、不修改单据状态。

## 内容

- 单据摘要、提交人/部门（不导出手机号/邮箱）；
- 费用明细（类别、说明、金额、日期、发票号、无票说明）；
- 规则命中快照（规则名、级别、条款号、提示、证据 JSON）；
- 最新 AI 预审（状态、风险等级/分数、建议决策、是否兜底、风险点、制度引用）；
- 工作流（run 状态、节点耗时、token、费用、错误）；
- ReAct 核查（报告与工具轨迹，最多 5 次）；
- 审批记录（层级、审批人、意见、处理时间）；
- 结算流水（登记/撤销/确认/强制关闭）；
- 凭证识别结论（类型、金额、日期、商户、票号、置信度、是否需人工核对）；
- 导出边界声明。

## 不导出什么

- 模型 `raw_response`；
- 票据原图/附件原文；
- 用户手机号/邮箱；
- 任何内部提示词/密钥。

## 边界

- 证据包是系统记录的可读汇总，不是财务报销的法定原始凭证；
- AI 只给建议，最终审批/付款仍由人决定；
- 规则命中是提交时的快照，规则后续变更不回溯改写历史；
- 金额/审批/结算以数据库为准；发现不一致时以原始凭证和财务复核为准。

## 测试

`backend/tests/test_evidence_pack.py`：

- 规则命中、审批、结算汇总；
- Markdown 导出；
- JSON 导出不含 `raw_response`；
- 本人/本部门经理/财务/admin 可读，其他部门经理 403；
- 单据不存在 404。

完整后端测试 512 个用例；前端 30 个用例。
