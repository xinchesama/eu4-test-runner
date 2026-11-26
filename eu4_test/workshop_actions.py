"""固定脚本与 AI 共用的建工坊动作入口。

两个决策方最终都调用 :func:`execute_workshop`。提案只能是 JSON 兼容的
``{"province": 正整数, "rationale": 简短公开依据}``，目标省份还须落在调用方
给定的候选白名单内。所有能力名和参数在本模块内写死，提案文本不会进入 RPC。

动作前后各读一次省份归属、施工队列与国库，形成可离线核对的回执。发指令前
发现已开工、已有工坊、非 MNG 会话、不可建或资金不足时一律拒绝，不发送任何
指令；发指令后队列或国库差额不符则记为 ``assertion_failed``。RPC 超时不重试，
调用方按回执里的 ``requires_state_check`` 自行核对游戏状态。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Callable

PLAYER = "MNG"
BUILDING = "workshop"
MAX_RATIONALE = 200
MONEY = Decimal("0.001")
CAPABILITIES = frozenset({"province.get", "country.get", "building.options", "building.build"})


def _receipt(proposal, candidate_provinces) -> dict:
    province = proposal.get("province") if isinstance(proposal, dict) else None
    rationale = proposal.get("rationale") if isinstance(proposal, dict) else None
    return {
        "action": "build_workshop",
        "status": "rejected",
        "reason": "",
        "province": province if isinstance(province, int) and not isinstance(province, bool) else None,
        "rationale": rationale if isinstance(rationale, str) else None,
        "player": PLAYER,
        "building": BUILDING,
        "cost": None,
        "treasury_before": None,
        "treasury_after": None,
        "treasury_delta": None,
        "queue_before": None,
        "queue_after": None,
        "game_reasons": [],
        "requires_state_check": False,
        "commands": [],
        "evidence": {},
    }


def _validate(proposal, candidate_provinces) -> str | None:
    if not isinstance(proposal, dict):
        return "提案必须是 JSON 对象"
    extra = set(proposal) - {"province", "rationale"}
    if extra:
        return "提案只允许 province 与 rationale"
    province = proposal.get("province")
    if isinstance(province, bool) or not isinstance(province, int) or province <= 0:
        return "province 必须是正整数"
    rationale = proposal.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip() or len(rationale) > MAX_RATIONALE:
        return "rationale 必须是简短的非空字符串"
    if any(ord(character) < 32 for character in rationale):
        return "rationale 不能包含控制字符"
    try:
        candidates = set(candidate_provinces)
    except TypeError:
        return "候选省份必须是可迭代的正整数集合"
    if any(isinstance(item, bool) or not isinstance(item, int) or item <= 0 for item in candidates):
        return "候选省份必须是正整数"
    if province not in candidates:
        return "目标省份不在候选白名单内"
    return None


def _money(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return number.quantize(MONEY)


def _show(number: Decimal | None) -> str | None:
    return f"{number:.3f}" if number is not None else None


def _ducats(option: dict) -> Decimal | None:
    costs = option.get("cost")
    if not isinstance(costs, list):
        return None
    total = Decimal("0")
    found = False
    for entry in costs:
        if not isinstance(entry, dict) or entry.get("resource") != "ducats":
            continue
        amount = _money(entry.get("amount"))
        if amount is None:
            return None
        total += amount
        found = True
    return total if found else None


def _ask(rpc: Callable, receipt: dict, capability: str, *args):
    assert capability in CAPABILITIES
    receipt["commands"].append({"name": capability, "args": list(args)})
    return rpc(capability, *args)


def execute_workshop(rpc: Callable, proposal: dict, candidate_provinces) -> dict:
    """通过同一个入口提交一次建工坊，返回 JSON 兼容的动作回执。

    ``rpc`` 与 ``Harmony.call(name, *args, timeout=...)`` 同形。回执 ``status``
    为 ``passed`` / ``rejected`` / ``assertion_failed`` / ``runtime_error``；
    ``evidence`` 保留每次调用的原样应答，供主控从独立存档交叉核对。
    """
    if not callable(rpc) and callable(getattr(rpc, "call", None)):
        rpc = rpc.call  # 允许直接注入 Harmony 实例，等价于注入它的 call 方法。
    if not callable(rpc):
        raise TypeError("rpc 必须是可调用函数")
    receipt = _receipt(proposal, candidate_provinces)
    problem = _validate(proposal, candidate_provinces)
    if problem:
        receipt["reason"] = problem
        return receipt

    province = proposal["province"]
    prefix = ("--province", str(province))
    try:
        province_before = _ask(rpc, receipt, "province.get", *prefix)
        country_before = _ask(rpc, receipt, "country.get", "--country", PLAYER)
        options_before = _ask(rpc, receipt, "building.options", *prefix)
    except Exception as error:
        receipt["reason"] = f"执行前核对失败：{type(error).__name__}: {error}"
        return receipt
    receipt["evidence"].update(province_before=province_before,
                               country_before=country_before,
                               options_before=options_before)

    if not isinstance(province_before, dict) or province_before.get("owner") != PLAYER:
        receipt["reason"] = "无法确认目标省份归属 MNG"
        return receipt
    built = province_before.get("buildings")
    if built is not None:
        if not isinstance(built, list):
            receipt["reason"] = "省份建筑信息无法确认"
            return receipt
        if BUILDING in built:
            receipt["reason"] = "目标省份已有工坊"
            return receipt
    if not isinstance(country_before, dict) or country_before.get("tag") != PLAYER:
        receipt["reason"] = "当前会话不是 MNG"
        return receipt
    treasury = _money(country_before.get("treasury"))
    if treasury is None:
        receipt["reason"] = "无法确认 MNG 国库余额"
        return receipt
    if not isinstance(options_before, dict):
        receipt["reason"] = "建筑面板应答无法确认"
        return receipt
    constructing = options_before.get("constructing")
    if constructing is not None:
        receipt["queue_before"] = constructing
        receipt["reason"] = "目标省份已有在建项目"
        return receipt
    offers = options_before.get("options")
    if not isinstance(offers, list):
        receipt["reason"] = "建筑面板选项无法确认"
        return receipt
    offer = next((item for item in offers
                  if isinstance(item, dict) and item.get("action") == "build"
                  and item.get("building") == BUILDING), None)
    if offer is None:
        receipt["reason"] = "建筑面板未提供工坊建造选项"
        return receipt
    reasons = offer.get("reasons") if isinstance(offer.get("reasons"), list) else []
    receipt["game_reasons"] = [str(item) for item in reasons]
    if offer.get("can") is not True:
        receipt["reason"] = "工坊当前不可建：" + "；".join(receipt["game_reasons"])
        return receipt
    cost = _ducats(offer)
    if cost is None or cost < 0:
        receipt["reason"] = "无法确认工坊的金币成本"
        return receipt
    if treasury < cost:
        receipt["reason"] = "国库金币不足以支付工坊报价"
        return receipt

    receipt["cost"] = _show(cost)
    receipt["treasury_before"] = _show(treasury)
    # 先记下指令再发出：即使指令超时，调用方也必须按回执核对状态，不得重发。
    receipt["requires_state_check"] = True
    try:
        answer = _ask(rpc, receipt, "building.build", "--province", str(province),
                      "--building", BUILDING)
    except Exception as error:
        receipt["status"] = "runtime_error"
        receipt["reason"] = f"建设指令状态未知：{type(error).__name__}: {error}"
        return receipt
    receipt["evidence"]["build_answer"] = answer

    try:
        options_after = _ask(rpc, receipt, "building.options", *prefix)
        country_after = _ask(rpc, receipt, "country.get", "--country", PLAYER)
        province_after = _ask(rpc, receipt, "province.get", *prefix)
    except Exception as error:
        receipt["status"] = "runtime_error"
        receipt["reason"] = f"动作后核对未完成：{type(error).__name__}: {error}"
        return receipt
    receipt["evidence"].update(options_after=options_after,
                               country_after=country_after,
                               province_after=province_after)

    queue = options_after.get("constructing") if isinstance(options_after, dict) else None
    receipt["queue_after"] = queue
    after_money = _money(country_after.get("treasury")) if isinstance(country_after, dict) else None
    delta = treasury - after_money if after_money is not None else None
    receipt["treasury_after"] = _show(after_money)
    receipt["treasury_delta"] = _show(delta)
    receipt["assertion"] = {
        "expect": "队列为 MNG 在建工坊且国库差额等于报价",
        "cost": receipt["cost"],
        "treasury_delta": receipt["treasury_delta"],
    }

    problems = []
    if not isinstance(queue, dict) or queue.get("building") != BUILDING:
        problems.append("施工队列未显示工坊")
    elif queue.get("builder") not in (None, PLAYER):
        problems.append("施工队列的建筑者不是 MNG")
    if delta is None or abs(delta - cost) > MONEY:
        problems.append("国库差额与报价不符")
    if not isinstance(province_after, dict) or province_after.get("owner") != PLAYER:
        problems.append("动作后省份归属发生变化")
    if problems:
        receipt["status"] = "assertion_failed"
        receipt["reason"] = "；".join(problems)
        return receipt

    receipt["status"] = "passed"
    receipt["reason"] = "工坊进入施工队列且国库差额与报价一致"
    return receipt
