"""
Checks, corrects and loads user-written strategies.

What a strategy may do is enforced in three steps:
  1. paste repair: code that does not compile is repaired for common copy/paste damage (curly quotes,
     non-breaking spaces, Markdown fences, tabs, a shared indent); every correction is reported, and
     code that already compiles is never changed;
  2. static safety check: only pure maths imports, no file, network, OS or clock access;
  3. smoke test: evaluate() is run over a short synthetic bar sequence twice, with the strategy's own
     default parameters and an empty starting state; both runs must give identical results, and every
     return value must have the right shape.

This is an in-process check, not a sandbox for untrusted multi-user code.
"""
import ast
import copy
import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
import textwrap
import traceback
from typing import Any, Optional

from glassledger.domain.models import Signal, Tick
from glassledger.domain.strategies.base import BaseStrategy

ALLOWED_MODULES = {"decimal", "typing", "math", "__future__"}
ALLOWED_GLASSLEDGER_MODULES = {
    "glassledger.domain.models",
    "glassledger.domain.strategies.base",
}
FORBIDDEN_CALLS = {"open", "eval", "exec", "compile", "__import__", "getattr", "setattr", "delattr", "globals", "vars", "input"}
FORBIDDEN_ATTRS = {"system", "popen", "spawn", "now", "utcnow", "today", "time", "sleep"}
SOURCE_NAME = "<strategy>"

ALLOWED_IMPORTS_TEXT = "decimal, math, typing, __future__, glassledger.domain.models and glassledger.domain.strategies.base"
ALWAYS_AVAILABLE_TEXT = "Decimal, Signal, Tick and BaseStrategy are always available"


class StrategySecurityError(Exception):
    """Raised when a user-submitted strategy breaks the safety or determinism rules or does not run."""


# ---------------------------------------------------------------- 1. paste repair

_QUOTES = {"“": '"', "”": '"', "„": '"', "″": '"', "‘": "'", "’": "'", "‚": "'", "′": "'"}
_SPACES = {" ": " ", " ": " ", " ": " ", " ": " ", "　": " "}
_INVISIBLE = {"​": "", "‌": "", "‍": "", "⁠": "", "﻿": ""}
_DASHES = {"−": "-", "–": "-"}


def _compiles(code: str) -> bool:
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def _lines_with(code: str, chars: dict[str, str]) -> list[int]:
    return [i for i, line in enumerate(code.splitlines(), 1) if any(c in line for c in chars)]


def _line_list(lines: list[int]) -> str:
    shown = ", ".join(str(n) for n in lines[:8])
    return f"line{'s' if len(lines) > 1 else ''} {shown}{', …' if len(lines) > 8 else ''}"


def prepare_source(code: str) -> tuple[str, list[str]]:
    """
    Repairs common copy/paste damage in code that does not compile, and lists each correction.
    Code that already compiles is returned unchanged.
    """
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    if _compiles(code):
        return code, []
    corrections: list[str] = []

    lines = code.split("\n")
    if any(ln.strip().startswith("```") for ln in lines):
        lines = [ln for ln in lines if not ln.strip().startswith("```")]
        corrections.append("Removed Markdown code fences (```).")
    code = "\n".join(lines)

    for chars, what in ((_QUOTES, "curly quotes with straight quotes"), (_SPACES, "non-breaking spaces with normal spaces"),
                        (_INVISIBLE, "invisible characters (zero-width spaces) by removing them"),
                        (_DASHES, "typographic minus/dash signs with '-'")):
        found = _lines_with(code, chars)
        if found:
            for bad, good in chars.items():
                code = code.replace(bad, good)
            corrections.append(f"Replaced {what} ({_line_list(found)}).")

    tabbed = [i for i, ln in enumerate(code.split("\n"), 1) if re.match(r"^[ ]*\t", ln)]
    if tabbed:
        code = "\n".join(re.sub(r"^[ \t]+", lambda m: m.group(0).expandtabs(4), ln) for ln in code.split("\n"))
        corrections.append(f"Converted tab indentation to 4 spaces ({_line_list(tabbed)}).")

    dedented = textwrap.dedent(code)
    if dedented != code:
        code = dedented
        corrections.append("Removed indentation shared by every line (the code must start at column 0).")

    code = code.strip("\n") + "\n"
    return code, corrections


# ---------------------------------------------------------------- 2. static safety check

def _is_bar_time_call(func: ast.Attribute) -> bool:
    """event.timestamp.time() is the bar's time of day, not a clock read."""
    return func.attr == "time" and isinstance(func.value, ast.Attribute) and func.value.attr == "timestamp"


def validate_strategy_source(source_code: str) -> list[str]:
    """Static safety check: allowed imports only, no file, network, OS or clock access. Returns violations."""
    try:
        tree = ast.parse(source_code)
    except SyntaxError as e:
        return [format_syntax_error(e, source_code)]

    violations = []
    for node in ast.walk(tree):
        where = f"Line {getattr(node, 'lineno', '?')}: "
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_MODULES:
                    violations.append(f"{where}import of '{alias.name}' is not allowed. Allowed imports: {ALLOWED_IMPORTS_TEXT}.")
        elif isinstance(node, ast.ImportFrom):
            mod_full = node.module or ""
            mod_root = mod_full.split(".")[0]
            if mod_root == "glassledger":
                if mod_full not in ALLOWED_GLASSLEDGER_MODULES:
                    violations.append(f"{where}import from '{mod_full}' is not allowed. Allowed imports: {ALLOWED_IMPORTS_TEXT}.")
            elif mod_root not in ALLOWED_MODULES:
                violations.append(f"{where}import from '{mod_full}' is not allowed. Allowed imports: {ALLOWED_IMPORTS_TEXT}.")

        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                violations.append(f"{where}calling '{node.func.id}()' is not allowed (no file access or dynamic code).")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in FORBIDDEN_ATTRS and not _is_bar_time_call(node.func):
                violations.append(
                    f"{where}calling '.{node.func.attr}()' is not allowed: a strategy must not read the clock or the system. "
                    "Use the bar's own time, event.timestamp (e.g. event.timestamp.hour)."
                )
    return violations


# ---------------------------------------------------------------- error messages

def _code_line(code: str, lineno: Optional[int]) -> str:
    lines = code.splitlines()
    return lines[lineno - 1].strip() if lineno and 0 < lineno <= len(lines) else ""


def format_syntax_error(e: SyntaxError, code: str) -> str:
    line = _code_line(code, e.lineno)
    hint = ""
    if isinstance(e, (IndentationError, TabError)):
        hint = " Indent the body of every class, def, if, for and while by 4 more spaces than its header, and use spaces only."
    elif "expected ':'" in (e.msg or ""):
        hint = " Lines starting with class, def, if, elif, else, for and while end with a colon ':'."
    return f"Line {e.lineno}: {e.msg}.{hint}" + (f"\n    {line}" if line else "")


def _hint_for(exc: BaseException, code_line: str, parameters: dict[str, Any]) -> str:
    text = str(exc)
    if isinstance(exc, TypeError) and "Decimal" in text and "float" in text:
        m = re.search(r"\b(\d+\.\d+)\b", code_line)
        example = f'Decimal("{m.group(1)}") instead of {m.group(1)}' if m else 'Decimal("0.98") instead of 0.98'
        return f"Prices are Decimal and cannot be mixed with float numbers. Write {example}, and Decimal(str(x)) for a parameter value."
    if isinstance(exc, KeyError):
        key = exc.args[0] if exc.args else "?"
        if "state" in code_line:
            return (f"The state has no key {key!r} yet: on the first bar the state is empty {{}}. "
                    f"Use state.get({key!r}, <starting value>).")
        return (f"Parameter {key!r} is missing. Add it to the default parameters (JSON), e.g. {{{key!r}: ...}}, "
                f"or read it with params.get({key!r}, <default>). Default parameters used in the check: {parameters or '{}'}.")
    if isinstance(exc, NameError):
        return f"Import it at the top, or define it. Allowed imports: {ALLOWED_IMPORTS_TEXT}; {ALWAYS_AVAILABLE_TEXT}."
    if isinstance(exc, AttributeError) and "Tick" in text:
        return "A bar (event) has: event.price (Decimal), event.volume (int), event.timestamp (UTC datetime), event.symbol and event.event_id."
    if isinstance(exc, ZeroDivisionError) or type(exc).__name__ in ("DivisionByZero", "InvalidOperation", "DivisionUndefined"):
        return "Division by zero or an invalid Decimal operation, often on the first bars before a window is full. Check lengths before dividing."
    if isinstance(exc, ValueError) and "invalid literal" in text:
        return "A parameter could not be converted to a number; check the default parameters (JSON)."
    return ""


def format_runtime_error(exc: BaseException, code: str, parameters: dict[str, Any]) -> str:
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == SOURCE_NAME]
    lineno = frames[-1].lineno if frames else None
    line = _code_line(code, lineno)
    hint = _hint_for(exc, line, parameters)
    where = f"Line {lineno}: " if lineno else ""
    return f"{where}{type(exc).__name__}: {exc}." + (f" {hint}" if hint else "") + (f"\n    {line}" if line else "")


# ---------------------------------------------------------------- 3. load and smoke test

def _smoke_ticks() -> list[Tick]:
    """Two sessions of 15-minute OHLC bars that fall and rise, so most strategies emit some signals."""
    ticks, price = [], Decimal("100.0000")
    for day in range(2):
        first_start = datetime(2025, 1, 6 + day, 3, 45, tzinfo=timezone.utc)  # 09:15 IST
        for b in range(25):
            i = day * 25 + b
            open_ = price
            price += Decimal("-0.8000") if (i // 8) % 2 == 0 else Decimal("0.9000")
            start = first_start + timedelta(minutes=15 * b)
            ticks.append(Tick(event_id=f"smoke_{i:03d}", symbol="SMOKE", price=price, volume=1000 + 37 * (i % 7),
                              open=open_, high=max(open_, price) + Decimal("0.3000"), low=min(open_, price) - Decimal("0.3000"),
                              timestamp=start + timedelta(minutes=15), bar_start=start))
    return ticks


def _instantiate(cls: type, parameters: Optional[dict[str, Any]]) -> BaseStrategy:
    """Creates the strategy; a class whose __init__ takes an argument receives the parameters, e.g. __init__(self, params=None)."""
    try:
        sig = inspect.signature(cls.__init__)
        takes_arg = any(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
                        for p in list(sig.parameters.values())[1:])
    except (TypeError, ValueError):
        takes_arg = False
    return cls(dict(parameters or {})) if takes_arg and cls.__init__ is not object.__init__ else cls()


def _check_result(result: Any) -> tuple[dict[str, Any], Any, dict[str, Any]]:
    if not isinstance(result, tuple) or len(result) != 3:
        raise StrategySecurityError(
            "evaluate() must return three values: (new_state, signal, snapshot), "
            f"e.g. return new_state, Signal.BUY, {{\"rsi\": \"28.5\"}}. It returned {type(result).__name__}: {result!r:.80}."
        )
    new_state, signal, snapshot = result
    if not isinstance(new_state, dict):
        raise StrategySecurityError(f"The first value returned (new_state) must be a dict, e.g. {{\"prices\": prices}}; got {new_state!r:.60}.")
    if signal is not None and str(signal) not in {s.value for s in Signal}:
        raise StrategySecurityError(f"The signal must be Signal.BUY, SELL or HOLD (or None for hold); got {signal!r:.60}.")
    if not isinstance(snapshot, dict):
        raise StrategySecurityError(f"The third value returned (snapshot) must be a dict of indicator values, e.g. {{}}; got {snapshot!r:.60}.")
    return new_state, signal, snapshot


def smoke_test_purity(strategy: BaseStrategy, parameters: Optional[dict[str, Any]] = None, code: str = "") -> bool:
    """
    Runs evaluate() over a short bar sequence twice from an empty state with the given parameters.
    Every result must have the right shape and both runs must be identical (no clock, randomness or hidden state).
    """
    params = dict(parameters or {})
    runs = []
    for _ in range(2):
        state: dict[str, Any] = {}
        outputs = []
        for tick in _smoke_ticks():
            try:
                result = strategy.evaluate(state, tick, copy.deepcopy(params))
            except StrategySecurityError:
                raise
            except Exception as e:  # the user's code failed: explain where and why
                raise StrategySecurityError(format_runtime_error(e, code, params)) from e
            state, signal, snapshot = _check_result(result)
            outputs.append(repr((state, signal, snapshot)))
        runs.append(outputs)
    if runs[0] != runs[1]:
        bar = next(i for i, (a, b) in enumerate(zip(*runs)) if a != b)
        raise StrategySecurityError(
            f"PURITY_BREACH: the same input gave different results (first difference at test bar {bar + 1}). "
            "Keep everything the strategy remembers in the returned state, not in class or global variables, "
            "and do not use the clock or random numbers."
        )
    return True


def _pick_class(namespace: dict[str, Any], class_name: str) -> tuple[type, Optional[str]]:
    candidates = [v for v in namespace.values() if isinstance(v, type) and issubclass(v, BaseStrategy) and v is not BaseStrategy]
    named = namespace.get(class_name)
    if isinstance(named, type):
        if not issubclass(named, BaseStrategy):
            raise StrategySecurityError(
                f"Class '{class_name}' must inherit from BaseStrategy: write 'class {class_name}(BaseStrategy):' "
                "and import it with 'from glassledger.domain.strategies.base import BaseStrategy'."
            )
        return named, None
    if len(candidates) == 1:
        found = candidates[0].__name__
        return candidates[0], f"Class name '{class_name}' was not found; using '{found}', the only strategy class in the code."
    if candidates:
        names = ", ".join(sorted(c.__name__ for c in candidates))
        raise StrategySecurityError(f"Class '{class_name}' was not found. The code defines several strategy classes ({names}); enter one of them as the class name.")
    plain = [v.__name__ for v in namespace.values() if isinstance(v, type) and hasattr(v, "evaluate")]
    hint = f" '{plain[0]}' has evaluate() but does not inherit from BaseStrategy: write 'class {plain[0]}(BaseStrategy):'." if plain else ""
    raise StrategySecurityError(f"No strategy class found: define 'class {class_name}(BaseStrategy):' with an evaluate() method.{hint}")


def _load(code: str, class_name: str, parameters: Optional[dict[str, Any]]) -> tuple[BaseStrategy, Optional[str]]:
    violations = validate_strategy_source(code)
    if violations:
        raise StrategySecurityError(f"Static analysis failed with {len(violations)} violation(s): {'; '.join(violations)}")
    # One namespace for globals and locals, as for a normal module: imports, helper functions and
    # constants defined at the top are visible inside the class and its methods.
    namespace: dict[str, Any] = {"__name__": "custom_strategy", "Decimal": Decimal, "Signal": Signal, "Tick": Tick, "BaseStrategy": BaseStrategy}
    try:
        exec(compile(code, SOURCE_NAME, "exec"), namespace)
    except Exception as e:
        raise StrategySecurityError(format_runtime_error(e, code, parameters or {})) from e
    cls, note = _pick_class(namespace, class_name)
    try:
        instance = _instantiate(cls, parameters)
    except TypeError as e:
        if "abstract" in str(e):
            raise StrategySecurityError(
                f"Class '{cls.__name__}' has no method named evaluate. Define it exactly as: def evaluate(self, state, event, params):"
            ) from e
        raise StrategySecurityError(format_runtime_error(e, code, parameters or {})) from e
    smoke_test_purity(instance, parameters, code)
    return instance, note


def load_strategy_from_source(source_code: str, class_name: str, parameters: Optional[dict[str, Any]] = None) -> BaseStrategy:
    """Validates, compiles, smoke-tests and instantiates a strategy (raises StrategySecurityError)."""
    code, _ = prepare_source(source_code)
    instance, _ = _load(code, class_name, parameters)
    return instance


def check_strategy(source_code: str, class_name: str, parameters: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """
    Full check for the Strategies page. Returns valid, stage, message, violations, the (corrected) code,
    the class name actually used and the list of automatic corrections.
    """
    code, corrections = prepare_source(source_code)
    result: dict[str, Any] = {"code": code, "class_name": class_name, "corrections": corrections}
    try:
        ast.parse(code)
    except SyntaxError as e:
        msg = format_syntax_error(e, code)
        return {**result, "valid": False, "stage": "SYNTAX", "violations": [msg], "message": msg}
    violations = validate_strategy_source(code)
    if violations:
        return {**result, "valid": False, "stage": "SAFETY_CHECK", "violations": violations,
                "message": f"{len(violations)} rule violation(s): " + " ".join(violations)}
    try:
        instance, note = _load(code, class_name, parameters)
    except StrategySecurityError as e:
        return {**result, "valid": False, "stage": "TEST_RUN", "violations": [str(e)], "message": str(e)}
    if note:
        corrections = corrections + [note]
    return {**result, "class_name": type(instance).__name__, "corrections": corrections, "valid": True, "stage": "PASSED",
            "violations": [],
            "message": "Code check passed: safe imports only, runs on test bars with the default parameters, and gives identical results on a repeat run."}
