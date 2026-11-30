"""
Pasted strategy code: valid Python is accepted (imports, helpers and the strategy's own parameter names
work), common paste damage is corrected automatically and reported, and real mistakes get a message
with the line number and a hint. Safety and determinism checks still apply.
"""
import uuid

import pytest
from fastapi import HTTPException

from glassledger.engine.strategy_loader import (
    StrategySecurityError, check_strategy, load_strategy_from_source, prepare_source,
)
from glassledger.web import server

HEAD = "from decimal import Decimal\nfrom glassledger.domain.models import Signal\nfrom glassledger.domain.strategies.base import BaseStrategy\n"


def strat(body: str, cls: str = "S", head: str = HEAD) -> str:
    return head + f"\n\nclass {cls}(BaseStrategy):\n    def evaluate(self, state, event, params):\n" + body


HOLD = "        return state, Signal.HOLD, {}\n"


# ---------------------------------------------------------------- valid code that used to be refused

@pytest.mark.parametrize("code", [
    "import math\n" + strat("        x = math.floor(2.5)\n" + HOLD),
    "from typing import Any\n" + HEAD + "\n\nclass S(BaseStrategy):\n    def evaluate(self, state: dict[str, Any], event, params: dict[str, Any]):\n" + HOLD,
    HEAD + "\n\ndef avg(xs):\n    return sum(xs) / len(xs)\n\n\nclass S(BaseStrategy):\n    def evaluate(self, state, event, params):\n        a = avg([event.price])\n" + HOLD,
    HEAD + "\nBAND = Decimal('0.02')\n\n\nclass S(BaseStrategy):\n    def evaluate(self, state, event, params):\n        b = event.price * BAND\n" + HOLD,
    "from __future__ import annotations\n" + strat(HOLD),
    strat("        if event.timestamp.time().hour >= 9:\n            pass\n" + HOLD),
], ids=["math-in-method", "typing-in-signature", "helper-function", "module-constant", "future-import", "bar-time"])
def test_valid_code_is_accepted(code):
    assert check_strategy(code, "S")["valid"], check_strategy(code, "S")


def test_strategy_own_parameter_names_are_used_in_the_check():
    code = strat("        w = int(params['window'])\n        k = Decimal(str(params['k']))\n" + HOLD)
    r = check_strategy(code, "S", {"window": 5, "k": "1.5"})
    assert r["valid"], r
    assert load_strategy_from_source(code, "S", {"window": 5, "k": "1.5"})


# ---------------------------------------------------------------- automatic corrections

def test_curly_quotes_and_odd_spaces_are_fixed_and_reported():
    code = strat("        x = {\u201ca\u201d: \u2018b\u2019}\n\u00a0\u00a0\u00a0\u00a0\u00a0\u00a0\u00a0\u00a0return state, Signal.HOLD, {}\n")
    r = check_strategy(code, "S")
    assert r["valid"], r
    assert any("quote" in c for c in r["corrections"]) and any("space" in c for c in r["corrections"])
    assert "\u201c" not in r["code"] and "\u00a0" not in r["code"]


def test_markdown_fences_tabs_and_shared_indent_are_fixed():
    inner = strat("\t\tx = 1\n\t\treturn state, Signal.HOLD, {}\n")
    code = "```python\n" + "\n".join("    " + ln if ln else ln for ln in inner.splitlines()) + "\n```\n"
    r = check_strategy(code, "S")
    assert r["valid"], r
    assert len(r["corrections"]) >= 3 and "```" not in r["code"] and "\t" not in r["code"]


def test_code_that_already_compiles_is_never_changed():
    code = strat("        s = '\u201cquoted\u201d'\n" + HOLD)
    fixed, corrections = prepare_source(code)
    assert fixed == code and corrections == []


def test_class_name_is_detected_when_the_form_differs():
    r = check_strategy(strat(HOLD, cls="MyStrategy"), "CustomStrategy")
    assert r["valid"] and r["class_name"] == "MyStrategy"
    assert any("MyStrategy" in n for n in r["corrections"])


def test_ambiguous_or_missing_class_is_explained():
    two = strat(HOLD, cls="A") + "\n\nclass B(BaseStrategy):\n    def evaluate(self, state, event, params):\n" + HOLD
    r = check_strategy(two, "C")
    assert not r["valid"] and "A" in r["message"] and "B" in r["message"]
    r = check_strategy(HEAD + "\n\nclass S:\n    def evaluate(self, state, event, params):\n" + HOLD, "S")
    assert not r["valid"] and "BaseStrategy" in r["message"]
    r = check_strategy(HEAD + "\n\nclass S(BaseStrategy):\n    def evalute(self, state, event, params):\n" + HOLD, "S")
    assert not r["valid"] and "evaluate" in r["message"]


# ---------------------------------------------------------------- clear errors

def test_syntax_error_shows_the_line():
    r = check_strategy(strat("        if event.price > 10\n            pass\n" + HOLD), "S")
    assert not r["valid"] and "Line 8" in r["message"] and "if event.price > 10" in r["message"]


def test_decimal_and_float_mix_gets_a_hint():
    r = check_strategy(strat("        stop = event.price * 0.98\n" + HOLD), "S")
    assert not r["valid"] and "Line 8" in r["message"] and 'Decimal("0.98")' in r["message"]


def test_missing_parameter_gets_a_hint():
    r = check_strategy(strat("        w = params['window']\n" + HOLD), "S", {"lookback": 20})
    assert not r["valid"] and "'window'" in r["message"] and "params.get" in r["message"]


def test_missing_state_key_on_first_bar_gets_a_hint():
    r = check_strategy(strat("        p = state['prices']\n" + HOLD), "S")
    assert not r["valid"] and "state.get" in r["message"]


@pytest.mark.parametrize("ret, words", [
    ("        return Signal.BUY\n", "(new_state, signal, snapshot)"),
    ("        return state, 'BUYY', {}\n", "BUY, SELL or HOLD"),
    ("        return None, Signal.HOLD, {}\n", "new_state"),
])
def test_wrong_return_value_is_explained(ret, words):
    r = check_strategy(strat(ret), "S")
    assert not r["valid"] and words in r["message"], r["message"]


# ---------------------------------------------------------------- safety and determinism still hold

@pytest.mark.parametrize("code, word", [
    ("import os\n" + strat(HOLD), "os"),
    (strat("        open('x')\n" + HOLD), "open"),
    (strat("        t = event.now()\n" + HOLD), "now"),
    (strat("        f = getattr(event, 'price')\n" + HOLD), "getattr"),
])
def test_unsafe_code_is_still_refused(code, word):
    r = check_strategy(code, "S")
    assert not r["valid"] and word in r["message"]
    with pytest.raises(StrategySecurityError):
        load_strategy_from_source(code, "S")


def test_impure_strategy_is_still_refused():
    code = HEAD + "\n\nclass S(BaseStrategy):\n    seen = []\n    def evaluate(self, state, event, params):\n        self.seen.append(1)\n        return state, Signal.HOLD, {'n': len(self.seen)}\n"
    r = check_strategy(code, "S")
    assert not r["valid"] and "same input" in r["message"]


# ---------------------------------------------------------------- API

def test_api_check_returns_corrected_code_and_register_stores_it():
    code = strat("        x = \u201cok\u201d\n" + HOLD, cls="Pasted")
    out = server.validate_custom_strategy(server.ValidateStrategyRequest(code=code, class_name="CustomStrategy"))
    assert out["valid"] and out["class_name"] == "Pasted" and "\u201c" not in out["code"] and out["corrections"]
    sid = f"paste_{uuid.uuid4().hex[:6]}"
    reg = server.submit_custom_strategy(server.SubmitStrategyRequest(
        strategy_id=sid, name="Pasted", class_name="CustomStrategy", code=code, default_parameters={}))
    assert reg["status"] == "REGISTERED" and reg["corrections"]
    from glassledger.storage.mongo import MongoStorage
    doc = MongoStorage().get_custom_strategy(sid)
    assert doc["class_name"] == "Pasted" and "\u201c" not in doc["source_code"]


def test_api_register_refuses_with_line_numbered_message():
    with pytest.raises(HTTPException) as e:
        server.submit_custom_strategy(server.SubmitStrategyRequest(
            strategy_id=f"bad_{uuid.uuid4().hex[:6]}", name="x", class_name="S",
            code=strat("        stop = event.price * 0.98\n" + HOLD), default_parameters={}))
    assert e.value.status_code == 400 and "Line 8" in e.value.detail
