"""建工坊动作入口的离线回归：只注入模拟 RPC，不接触游戏或任何文件设置。"""

from __future__ import annotations

from decimal import Decimal
import json
import unittest

from eu4_test.workshop_actions import PLAYER, execute_workshop


def _flag(args, name):
    if name not in args:
        raise AssertionError(f"模拟 RPC 收到缺少 {name} 的调用：{args}")
    return args[args.index(name) + 1]


class FakeRPC:
    """按 Harmony.call 形状应答，并在建工坊后推进模拟游戏状态。"""

    def __init__(self, *, province=183, owner=PLAYER, treasury="100.000", cost="50.000",
                 tag=PLAYER, buildable=True, reasons=None, constructing=None, buildings=None,
                 deduct=None, keep_queue_after=True, fail_at=None, fail_exc=None):
        self.province = province
        self.owner = owner
        self.treasury = Decimal(str(treasury))
        self.cost = Decimal(str(cost))
        self.tag = tag
        self.buildable = buildable
        self.reasons = list(reasons or [])
        self.constructing = constructing
        self.buildings = list(buildings or [])
        self.deduct = Decimal(str(deduct)) if deduct is not None else None
        self.keep_queue_after = keep_queue_after
        self.fail_at = fail_at
        self.fail_exc = fail_exc or TimeoutError("模拟超时")
        self.calls = []

    def __call__(self, name, *args, timeout=None):
        index = len(self.calls)
        self.calls.append((name, args))
        if index == self.fail_at:
            raise self.fail_exc
        if name == "province.get":
            province = int(_flag(args, "--province"))
            if province != self.province:
                return None
            return {"id": province, "name": "Beijing", "owner": self.owner,
                    "buildings": list(self.buildings)}
        if name == "country.get":
            if _flag(args, "--country") != PLAYER:
                raise AssertionError(f"非 MNG 查询：{args}")
            return {"tag": self.tag,
                    "treasury": float(self.treasury) if self.tag == PLAYER else None}
        if name == "building.options":
            province = int(_flag(args, "--province"))
            if province != self.province:
                return {"province": province, "constructing": None, "options": []}
            if self.constructing is None:
                offers = [{"action": "build", "building": "workshop", "can": self.buildable,
                           "reasons": list(self.reasons),
                           "cost": [{"resource": "ducats", "amount": float(self.cost)}]}]
            else:
                offers = [{"action": "cancel", "building": "workshop", "can": True,
                           "reasons": [], "cost": []}]
            return {"province": province, "constructing": self.constructing, "options": offers}
        if name == "building.build":
            if int(_flag(args, "--province")) != self.province or _flag(args, "--building") != "workshop":
                raise AssertionError(f"建设指令参数不符：{args}")
            self.treasury -= self.deduct if self.deduct is not None else self.cost
            if self.keep_queue_after:
                self.constructing = {"building": "workshop", "progress": 0.0,
                                     "finished": "1445.1.1", "builder": PLAYER}
            return None
        raise AssertionError(f"未知能力：{name}")

    def build_commands(self):
        return [call for call in self.calls if call[0] == "building.build"]


class WorkshopActionsTest(unittest.TestCase):
    def setUp(self):
        self.proposal = {"province": 183, "rationale": "北京可负担，先建工坊"}
        self.candidates = (183, 184, 185)

    def _run(self, rpc=None, proposal=None, candidates=None):
        return execute_workshop(rpc or FakeRPC(), proposal or self.proposal,
                                self.candidates if candidates is None else candidates)

    def test_fixed_and_ai_proposers_share_one_entry(self):
        fixed = self._run(proposal={"province": 183, "rationale": "固定规则：北京可建"})
        ai = self._run(proposal={"province": 183, "rationale": "模型判断：优先生产省"})
        self.assertEqual((fixed["status"], ai["status"]), ("passed", "passed"))
        self.assertEqual(fixed["action"], ai["action"])
        self.assertEqual(fixed["rationale"], "固定规则：北京可建")
        self.assertEqual(ai["rationale"], "模型判断：优先生产省")
        self.assertEqual(fixed["commands"], ai["commands"])
        self.assertEqual(fixed["treasury_delta"], "50.000")
        self.assertEqual(fixed["cost"], "50.000")

    def test_accepts_harmony_style_object_with_call_method(self):
        class HarmonyLike:
            def __init__(self):
                self.inner = FakeRPC()

            def call(self, name, *args, timeout=None):
                return self.inner(name, *args, timeout=timeout)

        api = HarmonyLike()
        result = execute_workshop(api, self.proposal, self.candidates)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(len(api.inner.build_commands()), 1)

    def test_passed_receipt_keeps_raw_evidence(self):
        result = self._run()
        self.assertEqual(result["queue_after"]["building"], "workshop")
        self.assertEqual(result["treasury_before"], "100.000")
        self.assertEqual(result["treasury_after"], "50.000")
        for name in ("province_before", "country_before", "options_before", "build_answer",
                     "options_after", "country_after", "province_after"):
            self.assertIn(name, result["evidence"])

    def test_unknown_province_is_rejected_without_command(self):
        rpc = FakeRPC(province=999)
        result = self._run(rpc)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("归属", result["reason"])
        self.assertEqual(rpc.build_commands(), [])

    def test_province_outside_whitelist_is_rejected_before_any_call(self):
        rpc = FakeRPC()
        result = self._run(rpc, candidates=(184, 185))
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(rpc.calls, [])

    def test_invalid_proposals_are_rejected_before_any_call(self):
        invalid = (
            {"province": "183", "rationale": "文本不是整数"},
            {"province": True, "rationale": "布尔不是正整数"},
            {"province": 0, "rationale": "非正整数"},
            {"province": 183, "rationale": ""},
            {"province": 183, "rationale": "x" * 201},
            {"province": 183, "rationale": "合法依据", "command": "不允许的字段"},
            ["提案不是对象"],
        )
        for proposal in invalid:
            with self.subTest(proposal=proposal):
                rpc = FakeRPC()
                result = self._run(rpc, proposal=proposal)
                self.assertEqual(result["status"], "rejected")
                self.assertEqual(rpc.calls, [])

    def test_foreign_owner_is_rejected(self):
        rpc = FakeRPC(owner="FRA")
        result = self._run(rpc)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(rpc.build_commands(), [])

    def test_non_mng_session_is_rejected(self):
        rpc = FakeRPC(tag="FRA")
        result = self._run(rpc)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(rpc.build_commands(), [])

    def test_already_constructing_is_rejected(self):
        rpc = FakeRPC(constructing={"building": "workshop", "builder": PLAYER, "progress": 0.3})
        result = self._run(rpc)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("在建", result["reason"])
        self.assertEqual(rpc.build_commands(), [])

    def test_existing_workshop_is_rejected(self):
        rpc = FakeRPC(buildings=["workshop"])
        result = self._run(rpc)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("已有工坊", result["reason"])
        self.assertEqual(rpc.build_commands(), [])

    def test_capacity_and_permission_failures_keep_game_reasons(self):
        for reason in ("治理容量不足", "没有建筑权限"):
            with self.subTest(reason=reason):
                rpc = FakeRPC(buildable=False, reasons=[reason])
                result = self._run(rpc)
                self.assertEqual(result["status"], "rejected")
                self.assertEqual(result["game_reasons"], [reason])
                self.assertIn(reason, result["reason"])
                self.assertEqual(rpc.build_commands(), [])

    def test_insufficient_funds_is_rejected(self):
        rpc = FakeRPC(treasury="10.000")
        result = self._run(rpc)
        self.assertEqual(result["status"], "rejected")
        self.assertIn("不足", result["reason"])
        self.assertEqual(rpc.build_commands(), [])

    def test_duplicate_submission_does_not_charge_twice(self):
        rpc = FakeRPC()
        first = self._run(rpc)
        second = self._run(rpc)
        self.assertEqual(first["status"], "passed")
        self.assertEqual(second["status"], "rejected")
        self.assertIn("在建", second["reason"])
        self.assertEqual(len(rpc.build_commands()), 1)
        self.assertEqual(rpc.treasury, Decimal("50.000"))

    def test_cost_mismatch_is_assertion_failed(self):
        rpc = FakeRPC(deduct="40.000")
        result = self._run(rpc)
        self.assertEqual(result["status"], "assertion_failed")
        self.assertIn("国库差额与报价不符", result["reason"])
        self.assertEqual(result["treasury_delta"], "40.000")
        self.assertEqual(len(rpc.build_commands()), 1)

    def test_missing_queue_is_assertion_failed(self):
        rpc = FakeRPC(keep_queue_after=False)
        result = self._run(rpc)
        self.assertEqual(result["status"], "assertion_failed")
        self.assertIn("队列", result["reason"])
        self.assertEqual(len(rpc.build_commands()), 1)

    def test_timeout_before_command_sends_nothing(self):
        rpc = FakeRPC(fail_at=2, fail_exc=TimeoutError("面板读取超时"))
        result = self._run(rpc)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(rpc.build_commands(), [])
        self.assertFalse(result["requires_state_check"])

    def test_timeout_after_command_is_flagged_for_state_check(self):
        rpc = FakeRPC(fail_at=4, fail_exc=TimeoutError("队列读取超时"))
        result = self._run(rpc)
        self.assertEqual(result["status"], "runtime_error")
        self.assertTrue(result["requires_state_check"])
        self.assertEqual(len(rpc.build_commands()), 1)
        self.assertIn("队列读取超时", result["reason"])

    def test_proposal_text_never_reaches_rpc_and_receipt_is_json(self):
        rationale = "C:\\tools\\evil.exe --run something"
        rpc = FakeRPC()
        result = self._run(rpc, proposal={"province": 183, "rationale": rationale})
        self.assertEqual(result["status"], "passed")
        for _, args in rpc.calls:
            self.assertNotIn(rationale, args)
        self.assertEqual(json.loads(json.dumps(result, ensure_ascii=False)), result)


if __name__ == "__main__":
    unittest.main()
