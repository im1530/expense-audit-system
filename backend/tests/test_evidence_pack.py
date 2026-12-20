"""
审核证据包接口测试（离线，使用测试库）
    覆盖：
        - 证据包能汇总规则命中、审批记录与结算流水；
        - Markdown/JSON 两种格式，JSON 不导出 raw_response；
        - 权限：本人/本部门经理/财务可读，其他部门经理 403；
        - 单据不存在 404。
"""
import json
import unittest
from datetime import datetime
from decimal import Decimal

from fastapi import HTTPException

import tests  # noqa: F401  必须先执行 tests/__init__，把 DATABASE_URL 指向测试库
from app.api.v1.agent import export_evidence_pack
from app.models import Approval, ApprovalStatus, ExpenseRuleHit, ExpenseSettlement
from app.models.expense import ExpenseStatus
from app.services.ai_review_service import create_review, execute_review
from app.services.evidence_service import build_evidence_pack
from tests.support import BaseTestCase, make_expense
from tests.test_workflow_trace_api import FakeAgent, make_outcome


class EvidencePackTest(BaseTestCase, unittest.TestCase):
    """审核证据包"""

    def _pending_expense(self):
        """造一张待审批单据。"""
        return make_expense(
            self.db,
            self.fx["users"]["employee"],
            status=ExpenseStatus.PENDING,
            flow_id=self.fx["flows"]["mgr"].id,
            amount=Decimal("1200.00"),
            category_id=self.fx["categories"]["rail"].id,
        )

    def _add_audit_data(self, expense):
        """补规则命中、审批记录和结算流水。"""
        self.db.add(
            ExpenseRuleHit(
                expense_id=expense.id,
                rule_id=1,
                rule_type="check_invoice_missing",
                rule_name="发票缺失提醒",
                clause_id="2.1",
                level="warn",
                message="明细缺少发票且未填写无票说明",
                evidence={"item_id": 1, "invoice_no": None},
            )
        )
        self.db.add(
            Approval(
                expense_id=expense.id,
                flow_id=self.fx["flows"]["mgr"].id,
                level=1,
                status=ApprovalStatus.APPROVED,
                approver_id=self.fx["users"]["manager"].id,
                comment="同意",
                acted_at=datetime(2026, 11, 24, 10, 0, 0),
            )
        )
        self.db.add(
            ExpenseSettlement(
                expense_id=expense.id,
                action="register",
                operator_id=self.fx["users"]["finance"].id,
                note="已登记",
                channel="bank",
                transaction_no="TEST-TXN-001",
            )
        )
        self.db.commit()

    def _run_ai(self, expense):
        """用假 Agent 跑一次预审，产生引用与工作流记录。"""
        log = create_review(self.db, expense_id=expense.id)
        execute_review(
            log.id,
            agent=FakeAgent(
                make_outcome(
                    citations=[
                        {
                            "clause_id": "2.2",
                            "doc": "费用报销管理制度",
                            "chapter": "2 报销单据与凭证",
                            "quote": "报销应提供合法有效的发票或有效凭证",
                        }
                    ]
                )
            ),
            session_factory=self.Session,
        )
        self.db.rollback()

    def test_pack_contains_rule_approval_settlement(self):
        """规则命中、审批、结算都能进入证据包。"""
        expense = self._pending_expense()
        self._add_audit_data(expense)

        pack = build_evidence_pack(self.db, expense, generated_by=self.fx["users"]["employee"])

        self.assertEqual(pack["expense"]["expense_no"], expense.expense_no)
        self.assertEqual(pack["rule_hits"][0]["rule_name"], "发票缺失提醒")
        self.assertEqual(pack["approvals"][0]["approver"], "manager_m1")
        self.assertEqual(pack["settlements"][0]["action_label"], "财务登记")
        self.assertIsNone(pack["ai_review"])
        self.assertEqual(pack["evidence_pack_version"], "1.0")

    def test_markdown_export(self):
        """Markdown 导出带标题、规则、审批与结算。"""
        expense = self._pending_expense()
        self._add_audit_data(expense)

        response = export_evidence_pack(
            expense.id,
            file_format="md",
            db=self.db,
            current_user=self.fx["users"]["employee"],
        )

        body = response.body.decode("utf-8")
        self.assertIn("markdown", response.media_type)
        self.assertIn("# 智审报销审核证据包", body)
        self.assertIn("发票缺失提醒", body)
        self.assertIn("财务登记", body)
        self.assertIn("evidence-", response.headers.get("Content-Disposition", ""))

    def test_json_export_excludes_raw_response(self):
        """JSON 导出包含 AI 引用/工作流，但不包含 raw_response。"""
        expense = self._pending_expense()
        self._run_ai(expense)

        response = export_evidence_pack(
            expense.id,
            file_format="json",
            db=self.db,
            current_user=self.fx["users"]["employee"],
        )
        payload = json.loads(response.body.decode("utf-8"))

        self.assertIn("application/json", response.media_type)
        self.assertEqual(payload["ai_review"]["policy_citations"][0]["clause_id"], "2.2")
        self.assertNotIn("raw_response", payload["ai_review"])
        self.assertNotIn("raw_response", payload)
        self.assertIsNotNone(payload["workflow"])
        self.assertIn("steps", payload["workflow"])

    def test_permissions(self):
        """本人/本部门经理/财务可读；其他部门经理 403。"""
        expense = self._pending_expense()

        for user in (
            self.fx["users"]["employee"],
            self.fx["users"]["manager"],
            self.fx["users"]["finance"],
            self.fx["users"]["admin"],
        ):
            response = export_evidence_pack(
                expense.id, file_format="md", db=self.db, current_user=user
            )
            self.assertEqual(response.status_code, 200)

        with self.assertRaises(HTTPException) as ctx:
            export_evidence_pack(
                expense.id,
                file_format="md",
                db=self.db,
                current_user=self.fx["users"]["manager2"],
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_missing_expense(self):
        """单据不存在：404。"""
        with self.assertRaises(HTTPException) as ctx:
            export_evidence_pack(
                999999,
                file_format="md",
                db=self.db,
                current_user=self.fx["users"]["employee"],
            )
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
