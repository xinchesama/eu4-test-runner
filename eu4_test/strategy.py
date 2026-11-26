"""CodeBuddy 的受限 JSON 策略接口。"""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess

MODEL = "hy4flash-free"


def decide(prompt: str, facts: dict, *, timeout: int = 90) -> dict:
    wrapper = shutil.which("codebuddy.cmd")
    if not wrapper:
        raise RuntimeError("未找到 CodeBuddy CLI")
    folder = Path(wrapper).parent
    node = folder / "node.exe"
    entry = folder / "node_modules/@tencent-ai/codebuddy-code/bin/codebuddy"
    if not node.is_file() or not entry.is_file():
        raise RuntimeError("CodeBuddy 安装缺少 Node 入口")
    value = prompt + "\n" + json.dumps(facts, ensure_ascii=False) + "\n"
    try:
        result = subprocess.run(
            [str(node), str(entry), "--print", "--input-format", "text", "--model",
             os.environ.get("EU4_CODEBUDDY_MODEL", MODEL), "--permission-mode", "plan", "--tools", ""],
            input=value.encode("utf-8"), capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"CodeBuddy 策略调用超过 {timeout} 秒") from error
    if result.returncode:
        raise RuntimeError("CodeBuddy 策略调用失败")
    reply = result.stdout.decode("utf-8", "replace").strip()
    fence = re.fullmatch(r"```(?:json)?\s*(\{.*\})\s*```", reply, re.DOTALL)
    proposal = json.loads(fence[1] if fence else reply)
    if not isinstance(proposal, dict):
        raise ValueError("策略必须返回 JSON 对象")
    return proposal
