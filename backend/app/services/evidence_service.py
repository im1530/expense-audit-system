"""
审核证据包服务（只读导出）
    把一张报销单的审核证据集中成一份可下载、可归档的文档/JSON：
        - 单据摘要、明细、规则命中；
        - 最新 AI 预审结论、制度引用、工作流节点轨迹；
        - ReAct 核查报告与工具轨迹；
        - 审批记录、结算流水、凭证识别结论。
    边界：
        - 只读：不触发预审、不调用模型、不修改任何状态；
        - 不导出 raw_response、票据原图、用户手机号/邮箱；
        - 权限由 API 层按“本人 / 审批人 / view_all”校验。
"""
from __future__ import annotations

import enum
import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.models import (
    AgentInvestigation,
    AIReviewLog,
    Approval,
    ApprovalFlow,
    Category,
    Department,
    Expense,
    ExpenseItem,
    ExpenseRuleHit,
    ExpenseSettlement,
    User,
)
from app.services.ai_review_service import get_latest_review
from app.services.workflow_trace_service import build_workflow_trace


# 证据包格式版本：字段变化时递增，便于历史归档对比
EVIDENCE_PACK_VERSION = "1.0"

# 结算动作的中文展示名
SETTLEMENT_ACTION_LABELS = {
    "register": "财务登记",
    "cancel": "撤销登记",
    "confirm": "提交人确认领取",
    "force_close": "管理员强制关闭",
}

# 导出边界说明（每次导出都附带，避免“证据包=完整法律凭证”的误解）
EVIDENCE_BOUNDARIES = [
    "本证据包由系统按当前数据库记录自动生成，不是财务报销的法定原始凭证。",
    "AI 预审只提供风险建议；最终审批/付款仍由人工完成。",
    "制度引用必须经过本轮检索与原文校验；规则命中按提交时快照导出。",
    "按数据最小化原则，不包含模型 raw_response、票据原图、手机号/邮箱等敏感字段。",
    "金额、审批、结算记录以数据库为准；如发现不一致，应以原始凭证和财务复核为准。",
]


def _jsonable(value: Any) -> Any:
    """递归转成可 JSON 序列化的值，金额保留 Decimal 字符串。"""
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, enum.Enum):
        return value.value
    return value


def _text(value: Any, default: str = "-") -> str:
    """转成 Markdown 单元格里的文本。"""
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _md_cell(value: Any, default: str = "-") -> str:
    """转义 Markdown 表格单元格，避免竖线和换行破坏表格。"""
    text = _text(value, default)
    return text.replace("|", "\\|").replace("\n", "<br>")


def _money(value: Any) -> str:
    """金额展示：两位小数；空值用 -。"""
    if value is None:
        return "-"
    try:
        return f"{Decimal(str(value)):.2f}"
    except Exception:
        return str(value)


def _status(value: Any) -> str:
    """枚举/字符串统一为字符串。"""
    if value is None:
        return "-"
    return str(value.value if hasattr(value, "value") else value)


def _user_name(user: User | None) -> str:
    """用户展示名，不导出手机号/邮箱。"""
    if user is None:
        return "系统"
    return user.full_name or user.username or f"用户#{user.id}"


def _build_items(db: Session, expense_id: int) -> list[dict]:
    """报销明细及类别快照。"""
    rows = (
        db.query(ExpenseItem, Category)
        .outerjoin(Category, ExpenseItem.category_id == Category.id)
        .filter(ExpenseItem.expense_id == expense_id)
        .order_by(ExpenseItem.id.asc())
        .all()
    )
    return [
        {
            "id": int(item.id),
            "category": category.name if category else None,
            "category_code": category.code if category else None,
            "category_limit": str(category.max_amount) if category and category.max_amount is not None else None,
            "description": item.description,
            "amount": _money(item.amount),
            "expense_date": _text(item.expense_date),
            "invoice_no": item.invoice_no,
            "no_invoice_reason": item.no_invoice_reason,
        }
        for item, category in rows
    ]


def _build_rule_hits(db: Session, expense_id: int) -> list[dict]:
    """规则命中快照。"""
    rows = (
        db.query(ExpenseRuleHit)
        .filter(ExpenseRuleHit.expense_id == expense_id)
        .order_by(ExpenseRuleHit.id.asc())
        .all()
    )
    return [
        {
            "id": int(hit.id),
            "rule_id": hit.rule_id,
            "rule_name": hit.rule_name,
            "rule_type": hit.rule_type,
            "level": hit.level,
            "clause_id": hit.clause_id,
            "message": hit.message,
            "evidence": _jsonable(hit.evidence),
            "created_at": _text(hit.created_at),
        }
        for hit in rows
    ]


def _build_ai_review(log: AIReviewLog | None) -> dict | None:
    """最新 AI 预审日志（明确排除 raw_response）。"""
    if log is None:
        return None
    return {
        "id": int(log.id),
        "status": _status(log.status),
        "risk_score": _money(log.risk_score),
        "risk_level": log.risk_level,
        "summary": log.summary,
        "findings": _jsonable(log.findings or []),
        "policy_citations": _jsonable(log.policy_citations or []),
        "decision": log.decision,
        "decision_reason": log.decision_reason,
        "is_fallback": bool(log.is_fallback),
        "model": log.model,
        "prompt_version": log.prompt_version,
        "policy_version": log.policy_version,
        "workflow_run_id": log.workflow_run_id,
        "latency_ms": log.latency_ms,
        "prompt_tokens": log.prompt_tokens,
        "completion_tokens": log.completion_tokens,
        "cost": _money(log.cost),
        "error_message": log.error_message,
        "created_at": _text(log.created_at),
    }


def _build_approvals(db: Session, expense_id: int) -> list[dict]:
    """审批轨迹（按层级、写入顺序）。"""
    rows = (
        db.query(Approval, User)
        .outerjoin(User, Approval.approver_id == User.id)
        .filter(Approval.expense_id == expense_id)
        .order_by(Approval.level.asc(), Approval.id.asc())
        .all()
    )
    return [
        {
            "id": int(approval.id),
            "level": approval.level,
            "status": _status(approval.status),
            "approver": _user_name(user) if approval.approver_id else None,
            "approver_role": _status(user.role) if user else None,
            "comment": approval.comment,
            "acted_at": _text(approval.acted_at),
            "created_at": _text(approval.created_at),
        }
        for approval, user in rows
    ]


def _build_settlements(db: Session, expense_id: int) -> list[dict]:
    """结算流水（只增不改）。"""
    rows = (
        db.query(ExpenseSettlement, User)
        .outerjoin(User, ExpenseSettlement.operator_id == User.id)
        .filter(ExpenseSettlement.expense_id == expense_id)
        .order_by(ExpenseSettlement.id.asc())
        .all()
    )
    return [
        {
            "id": int(settlement.id),
            "action": settlement.action,
            "action_label": SETTLEMENT_ACTION_LABELS.get(settlement.action, settlement.action),
            "operator": _user_name(user) if settlement.operator_id else "系统",
            "channel": settlement.channel,
            "transaction_no": settlement.transaction_no,
            "note": settlement.note,
            "created_at": _text(settlement.created_at),
        }
        for settlement, user in rows
    ]


def _build_agent_investigations(db: Session, expense_id: int) -> list[dict]:
    """最近 5 次 ReAct 核查记录（报告 + 工具轨迹）。"""
    rows = (
        db.query(AgentInvestigation)
        .filter(AgentInvestigation.expense_id == expense_id)
        .order_by(AgentInvestigation.id.desc())
        .limit(5)
        .all()
    )
    return [
        {
            "id": int(item.id),
            "status": item.status,
            "question": item.question,
            "report": item.report,
            "trace": _jsonable(item.trace or []),
            "model": item.model,
            "prompt_version": item.prompt_version,
            "latency_ms": item.latency_ms,
            "prompt_tokens": item.prompt_tokens,
            "completion_tokens": item.completion_tokens,
            "error_message": item.error_message,
            "created_at": _text(item.created_at),
        }
        for item in rows
    ]


def build_evidence_pack(
    db: Session,
    expense: Expense,
    *,
    generated_by: User | None = None,
) -> dict:
    """
    组装一张报销单的审核证据包。
        :param db: 数据库会话
        :param expense: 报销单
        :param generated_by: 导出人（可选）
        :return: JSON 可序列化的证据包字典
    """
    submitter = db.query(User).filter(User.id == expense.user_id).first()
    department = (
        db.query(Department).filter(Department.id == expense.department_id).first()
        if expense.department_id
        else None
    )
    flow = db.query(ApprovalFlow).filter(ApprovalFlow.id == expense.flow_id).first() if expense.flow_id else None
    workflow = build_workflow_trace(db, expense.id)
    workflow_data = _jsonable(workflow) if workflow is not None else None

    return {
        "evidence_pack_version": EVIDENCE_PACK_VERSION,
        "generated_at": _text(datetime.now().astimezone()),
        "generated_by": _user_name(generated_by) if generated_by is not None else "系统",
        "expense": {
            "id": int(expense.id),
            "expense_no": expense.expense_no,
            "title": expense.title,
            "status": _status(expense.status),
            "total_amount": _money(expense.total_amount),
            "risk_level": expense.risk_level,
            "risk_score": _money(expense.risk_score),
            "risk_source": expense.risk_source,
            "ai_reviewed_result": expense.ai_reviewed_result,
            "description": expense.description,
            "remark": expense.remark,
            "approval_chain": _jsonable(expense.approval_chain),
            "current_level": expense.current_level,
            "flow": flow.name if flow else None,
            "submitter": {
                "name": _user_name(submitter),
                "username": submitter.username if submitter else None,
                "role": _status(submitter.role) if submitter else None,
                "department": department.name if department else None,
            },
            "submitted_at": _text(expense.submitted_at),
            "approved_at": _text(expense.approved_at),
            "registered_at": _text(expense.registered_at),
            "paid_at": _text(expense.paid_at),
            "confirmed_at": _text(expense.confirmed_at),
            "closed_at": _text(expense.closed_at),
            "cancelled_at": _text(expense.cancelled_at),
        },
        "items": _build_items(db, expense.id),
        "rule_hits": _build_rule_hits(db, expense.id),
        "ai_review": _build_ai_review(get_latest_review(db, expense.id)),
        "workflow": workflow_data,
        "agent_investigations": _build_agent_investigations(db, expense.id),
        "approvals": _build_approvals(db, expense.id),
        "settlements": _build_settlements(db, expense.id),
        "documents": workflow_data.get("documents", []) if workflow_data else [],
        "evidence_boundaries": list(EVIDENCE_BOUNDARIES),
    }


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    """生成 Markdown 表格；rows 为空时返回空列表提示由调用方处理。"""
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(value) for value in row) + " |")
    return "\n".join(lines)


def render_markdown(pack: dict) -> str:
    """
    把证据包渲染成可读 Markdown。
        :param pack: build_evidence_pack 的结果
        :return: Markdown 文本
    """
    expense = pack["expense"]
    lines: list[str] = [
        "# 智审报销审核证据包",
        "",
        f"- 单据号：{expense['expense_no']}",
        f"- 标题：{expense['title']}",
        f"- 导出时间：{pack['generated_at']}",
        f"- 导出人：{pack['generated_by']}",
        f"- 证据包版本：{pack['evidence_pack_version']}",
        "",
        "## 1. 单据摘要",
        "",
        _table(
            ["项目", "内容"],
            [
                ["提交人", f"{expense['submitter']['name']}（{expense['submitter']['username']}）"],
                ["部门", expense["submitter"]["department"]],
                ["角色", expense["submitter"]["role"]],
                ["当前状态", expense["status"]],
                ["审批流", expense["flow"]],
                ["总金额", expense["total_amount"]],
                ["风险等级/分数", f"{expense['risk_level'] or '-'} / {expense['risk_score'] or '-'}"],
                ["风险来源", expense["risk_source"]],
                ["当前审批层级", expense["current_level"]],
                ["提交时间", expense["submitted_at"]],
                ["审批通过时间", expense["approved_at"]],
                ["登记时间", expense["registered_at"]],
                ["确认领取时间", expense["paid_at"]],
            ],
        ),
        "",
    ]
    if expense.get("ai_reviewed_result"):
        lines.extend(["### AI 结论摘要", "", expense["ai_reviewed_result"], ""])

    lines.extend(["## 2. 费用明细", ""])
    items = pack["items"]
    if items:
        lines.append(
            _table(
                ["类别", "说明", "金额", "发生日期", "发票号", "无票说明"],
                [
                    [
                        item["category"],
                        item["description"],
                        item["amount"],
                        item["expense_date"],
                        item["invoice_no"],
                        item["no_invoice_reason"],
                    ]
                    for item in items
                ],
            )
        )
    else:
        lines.append("无明细。")
    lines.append("")

    lines.extend(["## 3. 规则命中", ""])
    if pack["rule_hits"]:
        lines.append(
            _table(
                ["规则", "类型", "级别", "条款", "提示", "证据"],
                [
                    [
                        hit["rule_name"],
                        hit["rule_type"],
                        hit["level"],
                        hit["clause_id"],
                        hit["message"],
                        hit["evidence"],
                    ]
                    for hit in pack["rule_hits"]
                ],
            )
        )
    else:
        lines.append("未命中规则。")
    lines.append("")

    lines.extend(["## 4. AI 预审结论", ""])
    ai_review = pack["ai_review"]
    if ai_review is None:
        lines.append("尚无 AI 预审记录。")
    else:
        lines.append(f"- 状态：{ai_review['status']}")
        lines.append(f"- 风险等级：{ai_review['risk_level'] or '-'}（{ai_review['risk_score'] or '-'}）")
        lines.append(f"- 建议决策：{ai_review['decision'] or '-'}；{ai_review['decision_reason'] or ''}")
        lines.append(f"- 是否规则兜底：{'是' if ai_review['is_fallback'] else '否'}")
        lines.append(f"- 模型/版本：{ai_review['model'] or '-'} / Prompt {ai_review['prompt_version'] or '-'} / 制度 {ai_review['policy_version'] or '-'}")
        lines.append("")
        if ai_review.get("findings"):
            lines.append("### 风险点")
            lines.append("")
            lines.append(
                _table(
                    ["类型", "级别", "说明", "证据", "建议", "条款"],
                    [
                        [
                            finding.get("type"),
                            finding.get("level"),
                            finding.get("message"),
                            finding.get("evidence"),
                            finding.get("suggestion"),
                            finding.get("clause_id"),
                        ]
                        for finding in ai_review["findings"]
                    ],
                )
            )
            lines.append("")
        if ai_review.get("policy_citations"):
            lines.append("### 制度引用")
            lines.append("")
            lines.append(
                _table(
                    ["条款", "制度", "章节", "原文摘录"],
                    [
                        [
                            citation.get("clause_id"),
                            citation.get("doc"),
                            citation.get("chapter"),
                            citation.get("quote"),
                        ]
                        for citation in ai_review["policy_citations"]
                    ],
                )
            )
            lines.append("")

    lines.extend(["## 5. 工作流轨迹", ""])
    workflow = pack["workflow"]
    if workflow is None:
        lines.append("尚无 AI 预审工作流轨迹。")
    else:
        lines.append(
            f"- 运行：#{workflow['run_id']}；状态：{workflow['status']}；"
            f"模型：{workflow['model'] or '-'}；Prompt：{workflow['prompt_version'] or '-'}；"
            f"制度：{workflow['policy_version'] or '-'}"
        )
        lines.append(
            f"- 决策：{workflow['decision'] or '-'}；token：入 {workflow['prompt_tokens']} / 出 {workflow['completion_tokens']}；"
            f"费用：{workflow['cost']}"
        )
        if workflow.get("steps"):
            lines.append("")
            lines.append(
                _table(
                    ["节点", "尝试", "状态", "耗时(ms)", "输入token", "输出token", "错误"],
                    [
                        [
                            step["node"],
                            step["attempt"],
                            step["status"],
                            step["latency_ms"],
                            step["prompt_tokens"],
                            step["completion_tokens"],
                            step["error_message"],
                        ]
                        for step in workflow["steps"]
                    ],
                )
            )
    lines.append("")

    lines.extend(["## 6. ReAct 补充核查", ""])
    agents = pack["agent_investigations"]
    if not agents:
        lines.append("尚无 ReAct 核查记录。")
    else:
        for agent in agents:
            lines.append(f"### 核查 #{agent['id']}（{agent['status']}）")
            lines.append("")
            if agent.get("question"):
                lines.append(f"- 问题：{agent['question']}")
            lines.append(f"- 模型：{agent.get('model') or '-'}；耗时：{agent.get('latency_ms')} ms")
            if agent.get("report"):
                lines.extend(["", agent["report"], ""])
            if agent.get("trace"):
                lines.append("工具轨迹（JSON）：")
                lines.append("")
                lines.append("```json")
                lines.append(json.dumps(agent["trace"], ensure_ascii=False, indent=2))
                lines.append("```")
                lines.append("")
    lines.append("")

    lines.extend(["## 7. 审批记录", ""])
    approvals = pack["approvals"]
    if approvals:
        lines.append(
            _table(
                ["层级", "状态", "审批人", "角色", "意见", "处理时间"],
                [
                    [
                        approval["level"],
                        approval["status"],
                        approval["approver"],
                        approval["approver_role"],
                        approval["comment"],
                        approval["acted_at"],
                    ]
                    for approval in approvals
                ],
            )
        )
    else:
        lines.append("暂无审批记录。")
    lines.append("")

    lines.extend(["## 8. 结算流水", ""])
    settlements = pack["settlements"]
    if settlements:
        lines.append(
            _table(
                ["动作", "操作人", "渠道", "流水号", "备注", "时间"],
                [
                    [
                        settlement["action_label"],
                        settlement["operator"],
                        settlement["channel"],
                        settlement["transaction_no"],
                        settlement["note"],
                        settlement["created_at"],
                    ]
                    for settlement in settlements
                ],
            )
        )
    else:
        lines.append("暂无结算流水。")
    lines.append("")

    lines.extend(["## 9. 凭证识别结论", ""])
    documents = pack["documents"]
    if documents:
        lines.append(
            _table(
                ["附件ID", "类型", "金额", "日期", "商户/收款方", "票号", "状态", "需人工核对"],
                [
                    [
                        document["attachment_id"],
                        document["document_type"],
                        document["amount"],
                        document["document_date"],
                        document["counterparty"],
                        document["identifier"],
                        document["status"],
                        document["needs_manual_review"],
                    ]
                    for document in documents
                ],
            )
        )
    else:
        lines.append("暂无凭证识别结论。")
    lines.append("")

    lines.extend(["## 10. 导出边界", ""])
    for boundary in pack["evidence_boundaries"]:
        lines.append(f"- {boundary}")
    lines.append("")
    return "\n".join(lines)
