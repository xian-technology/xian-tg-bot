"""The Telegram lottery has a different API from the library's commit/reveal lottery."""

import ast
import json
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "plg" / "lottery"


def test_bot_targets_its_own_lottery_interface() -> None:
    name = json.loads((PLUGIN / "cfg/lottery.json").read_text())["contract"]
    assert name == "con_tg_lottery"
    source = ast.parse((PLUGIN / "res" / f"{name}.py").read_text())
    start = next(f for f in source.body if isinstance(f, ast.FunctionDef) and f.name == "lottery_start")
    assert [a.arg for a in start.args.args] == ["lottery_id", "token_contract", "total_amount"]
