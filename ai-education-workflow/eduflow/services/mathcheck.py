"""Symbolic checking of math answers with SymPy: deterministic, explainable, and safe with untrusted input.

Student text never reaches ``eval`` as written. ``parse`` tokenizes it against a whitelist (numbers, single-letter
variables, a few named functions and operators), rebuilds a clean string from the tokens, and only then hands it to
SymPy's parser with a namespace limited to SymPy number and symbol constructors. Size limits stop expressions that
would take too long (huge powers, very long input).

Equivalence is decided by exact rational arithmetic where possible and by evaluating both expressions at random
points otherwise (no open-ended ``simplify``), so a check always finishes quickly.
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, field

import sympy as sp
from sympy.parsing.sympy_parser import (
    convert_xor,
    implicit_multiplication_application,
    parse_expr,
    standard_transformations,
)

MAX_LEN = 200
MAX_EXPONENT = 400
MAX_NUMBER = 10**30
FUNCS = {"sqrt": sp.sqrt, "sin": sp.sin, "cos": sp.cos, "tan": sp.tan, "log": sp.log, "ln": sp.log, "exp": sp.exp,
         "abs": sp.Abs, "pi": sp.pi}
_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?|\.\d+)|([A-Za-z]+)|(\*\*|<=|>=|!=|[-+*/()=^<>]))")
_TRANSFORMS = standard_transformations + (implicit_multiplication_application, convert_xor)
_GLOBALS = {"Integer": sp.Integer, "Float": sp.Float, "Rational": sp.Rational, "Symbol": sp.Symbol,
            "Mul": sp.Mul, "Add": sp.Add, "Pow": sp.Pow, **FUNCS}
_UNICODE = {"−": "-", "–": "-", "×": "*", "·": "*", "÷": "/", "²": "^2", "³": "^3", "√": "sqrt", "π": "pi",
            "≤": "<=", "≥": ">=", "≠": "!="}


class MathParseError(ValueError):
    pass


def _clean(text: str) -> str:
    s = (text or "").strip()
    for a, b in _UNICODE.items():
        s = s.replace(a, b)
    s = re.sub(r"(\d),(\d{3})(?!\d)", r"\1\2", s)  # 1,000 -> 1000 (thousands separator)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", s)  # percent
    s = re.sub(r"^(\d+)\s+(\d+)\s*/\s*(\d+)$", r"(\1+\2/\3)", s)  # mixed number 1 1/2
    s = s.rstrip(".")
    return s


def _sanitize(text: str) -> str:
    s = _clean(text)
    if not s or len(s) > MAX_LEN:
        raise MathParseError("empty or too long")
    pos, out = 0, []
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            raise MathParseError(f"unexpected character {s[pos]!r}")
        num, ident, op = m.groups()
        if num:
            if len(num.replace(".", "")) > 30:
                raise MathParseError("number too long")
            out.append(num)
        elif ident:
            if ident in FUNCS:
                out.append(ident)
            elif len(ident) == 1:
                out.append(ident)
            elif all(len(c) == 1 for c in ident) and len(ident) <= 4 and ident.isalpha() and ident.islower():
                out.append("*".join(ident))  # "xy" -> x*y
            else:
                raise MathParseError(f"unknown name {ident!r}")
        else:
            out.append(op)
        pos = m.end()
    return " ".join(out)


def _check_size(expr) -> None:
    for node in sp.preorder_traversal(expr):
        if isinstance(node, sp.Pow) and node.exp.is_number and abs(float(node.exp)) > MAX_EXPONENT:
            raise MathParseError("exponent too large")
        if node.is_Number and node.is_finite and abs(node) > MAX_NUMBER:
            raise MathParseError("number too large")


def _parse_side(s: str):
    try:
        expr = parse_expr(s, local_dict={}, global_dict=dict(_GLOBALS), transformations=_TRANSFORMS, evaluate=False)
    except (SyntaxError, TypeError, ValueError, AttributeError, sp.SympifyError, TokenError) as e:
        raise MathParseError(f"could not read the expression: {e}") from e
    _check_size(expr)
    return expr


from tokenize import TokenError  # noqa: E402  (used above in the except clause)

_REL = {"=": sp.Eq, "<": sp.StrictLessThan, ">": sp.StrictGreaterThan, "<=": sp.LessThan, ">=": sp.GreaterThan}


@dataclass
class Parsed:
    kind: str  # expr, eq, rel, set
    value: object
    raw: object = None  # unevaluated form (to check simplification)
    items: list = field(default_factory=list)


def parse(text: str) -> Parsed:
    """Parse an answer: an expression, an equation (x = 3), an inequality (x > 2) or a list (2, -3)."""
    clean = _clean(text)
    if "," in clean:  # list of solutions
        parts = [p for p in clean.split(",") if p.strip()]
        if len(parts) > 10:
            raise MathParseError("too many values")
        return Parsed("set", None, items=[parse(p) for p in parts])
    sanitized = _sanitize(clean)
    for op in ("<=", ">=", "=", "<", ">"):
        if f" {op} " in f" {sanitized} ":
            left, right = sanitized.split(f" {op} ", 1)
            lhs, rhs = _parse_side(left), _parse_side(right)
            if op == "=":
                return Parsed("eq", (lhs.doit(), rhs.doit()), raw=(lhs, rhs))
            return Parsed("rel", (op, lhs.doit(), rhs.doit()), raw=(lhs, rhs))
    raw = _parse_side(sanitized)
    return Parsed("expr", raw.doit(), raw=raw)


def _values(expr, symbols, points) -> list[complex]:
    out = []
    for pt in points:
        try:
            v = complex(expr.subs(dict(zip(symbols, pt, strict=True))).evalf(15))
        except (TypeError, ValueError, ZeroDivisionError, OverflowError):
            v = complex("nan")
        out.append(v)
    return out


def equivalent(a, b, tolerance: float = 1e-9) -> bool:
    """Two SymPy expressions are equal: exactly when both are numbers, else at 8 random points."""
    a, b = sp.sympify(a), sp.sympify(b)
    syms = sorted(a.free_symbols | b.free_symbols, key=lambda s: s.name)
    if not syms:
        try:
            if a.is_Rational and b.is_Rational:
                return a == b
            va, vb = complex(a.evalf(20)), complex(b.evalf(20))
        except (TypeError, ValueError):
            return False
        scale = max(1.0, abs(vb))
        return abs(va - vb) <= tolerance * scale
    rng = random.Random(20261228)
    points = [[rng.uniform(0.5, 3.5) * rng.choice([1, -1]) for _ in syms] for _ in range(8)]
    va, vb = _values(a, syms, points), _values(b, syms, points)
    good = 0
    for x, y in zip(va, vb, strict=True):
        if any(math.isnan(z.real) or math.isnan(z.imag) for z in (x, y)):
            continue
        if abs(x - y) > 1e-7 * max(1.0, abs(y)):
            return False
        good += 1
    return good >= 4


def _solution_value(p: Parsed):
    """'x = 3' -> 3 (a variable on one side and a value on the other)."""
    if p.kind == "eq":
        lhs, rhs = p.value
        if isinstance(lhs, sp.Symbol) and not rhs.free_symbols:
            return rhs
        if isinstance(rhs, sp.Symbol) and not lhs.free_symbols:
            return lhs
    return None


def _as_set(p: Parsed) -> list:
    if p.kind == "set":
        vals = []
        for item in p.items:
            v = _solution_value(item)
            vals.append(v if v is not None else (item.value if item.kind == "expr" else None))
        return vals
    v = _solution_value(p)
    return [v if v is not None else (p.value if p.kind == "expr" else None)]


@dataclass
class MathResult:
    correct: bool
    credit: float  # share of the points
    tags: list[str]
    note: str
    confidence: float = 1.0


def _is_unsimplified_fraction(raw) -> bool:
    """6/8 written as such (not 3/4). With evaluate=False the parser keeps the student's form."""
    if raw is None:
        return False
    if isinstance(raw, sp.Mul) and len(raw.args) == 2:
        num, den = raw.args
        if isinstance(den, sp.Pow) and den.exp == -1 and num.is_Integer and den.base.is_Integer:
            return math.gcd(int(num), int(den.base)) > 1 or int(den.base) in (1, -1)
    return False


def check(answer: str, key: str, *, tolerance: float = 0.0, form: str | None = None,
          partial: dict | None = None) -> MathResult:
    """Compare a student's math answer with the key.

    ``form``: "simplified" (fractions in lowest terms), "decimal" or "fraction" — an equivalent answer in another
    form earns ``partial["form"]`` (default half). ``partial`` may also give credit for diagnosed slips, e.g.
    {"sign_error": 0.5}. Tags name the error pattern for analytics (sign_error, reciprocal, place_value, ...)."""
    partial = partial or {}
    try:
        k = parse(key)
    except MathParseError as e:
        raise ValueError(f"answer key does not parse: {e}") from e
    try:
        s = parse(answer)
    except MathParseError as e:
        return MathResult(False, 0.0, ["unreadable"], f"could not read the answer ({e})", confidence=0.4)

    # Inequalities: same direction and boundary.
    if k.kind == "rel" or s.kind == "rel":
        if k.kind == s.kind == "rel":
            (ko, kl, kr), (so, sl, sr) = k.value, s.value
            ok = equivalent(sp.Add(kl, -kr), sp.Add(sl, -sr)) and ko == so
            flipped = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}
            if not ok and flipped.get(ko) == so and equivalent(sp.Add(kl, -kr), -sp.Add(sl, -sr)):
                ok = True
            if ok:
                return MathResult(True, 1.0, [], "equivalent inequality")
            if equivalent(sp.Add(kl, -kr), sp.Add(sl, -sr)) or equivalent(sp.Add(kl, -kr), -sp.Add(sl, -sr)):
                return MathResult(False, float(partial.get("direction", 0)), ["inequality_direction"],
                                  "boundary right, direction wrong")
        return MathResult(False, 0.0, [], "not the expected inequality")

    # Equations as keys ("y = 2x + 1") compare the whole relation; solutions compare values.
    if k.kind == "eq" and _solution_value(k) is None:
        if s.kind == "eq":
            kd, sd = sp.Add(k.value[0], -k.value[1]), sp.Add(s.value[0], -s.value[1])
            if equivalent(kd, sd) or equivalent(kd, -sd):
                return MathResult(True, 1.0, [], "equivalent equation")
        return MathResult(False, 0.0, [], "not an equivalent equation")

    kv, sv = _as_set(k), _as_set(s)
    if None in kv or None in sv:
        return MathResult(False, 0.0, ["form"], "answer is not in the expected form", confidence=0.6)

    def same(a, b) -> bool:
        if tolerance and not (a.free_symbols or b.free_symbols):
            try:
                return abs(float(a) - float(b)) <= tolerance
            except TypeError:
                return False
        return equivalent(a, b)

    if len(kv) > 1 or len(sv) > 1:
        matched = sum(1 for x in kv if any(same(y, x) for y in sv))
        extra = len(sv) - matched
        if matched == len(kv) and extra == 0:
            return MathResult(True, 1.0, [], "all solutions")
        credit = (matched / len(kv)) * float(partial.get("some_solutions", 0.5)) if matched else 0.0
        return MathResult(False, credit, ["missing_solution" if matched < len(kv) else "extra_solution"],
                          f"{matched} of {len(kv)} solutions")

    a, b = sv[0], kv[0]
    if same(a, b):
        raw = s.raw if s.kind == "expr" else (s.raw[1] if s.kind == "eq" else None)
        if form == "simplified" and "%" not in answer and _is_unsimplified_fraction(raw):
            return MathResult(False, float(partial.get("form", 0.5)), ["unsimplified"], "equivalent but not simplified")
        if form == "decimal" and isinstance(a, sp.Rational) and "/" in answer:
            return MathResult(False, float(partial.get("form", 0.5)), ["form"], "equivalent, but a decimal was asked for")
        if form == "fraction" and "." in answer:
            return MathResult(False, float(partial.get("form", 0.5)), ["form"], "equivalent, but a fraction was asked for")
        return MathResult(True, 1.0, [] if a == b or not (a.is_Number and b.is_Number) else ["equivalent_form"],
                          "equivalent")
    tags = diagnose(a, b)
    credit = max([float(partial.get(t, 0)) for t in tags] or [0.0])
    return MathResult(False, credit, tags, "not equivalent" + (f" ({', '.join(tags)})" if tags else ""))


def diagnose(student, key) -> list[str]:
    """Common error patterns, for analytics and targeted practice (never for the grade by themselves)."""
    tags = []
    if student.free_symbols or key.free_symbols:
        if equivalent(student, -key):
            tags.append("sign_error")
        return tags
    try:
        sv, kv = complex(student.evalf()), complex(key.evalf())
    except (TypeError, ValueError):
        return tags
    if sv.imag or kv.imag:
        return tags
    s, k = sv.real, kv.real
    if k and abs(s + k) < 1e-9 * max(1, abs(k)):
        tags.append("sign_error")
    elif k and s and abs(s * k - 1) < 1e-9:
        tags.append("reciprocal")
    elif k and s and any(abs(s - k * f) < 1e-9 * max(1, abs(k * f)) for f in (10, 100, 0.1, 0.01)):
        tags.append("place_value")
    elif k and abs(s - k) <= 0.01 * abs(k):
        tags.append("rounding")
    elif k and abs(s - k) <= 0.15 * abs(k):
        tags.append("calculation_error")
    return tags


def solves(answer: str, equation: str) -> bool:
    """True when the answer satisfies the equation (used to verify generated answer keys)."""
    e = parse(equation)
    if e.kind != "eq":
        return False
    lhs, rhs = e.value
    syms = sorted((lhs.free_symbols | rhs.free_symbols), key=lambda s: s.name)
    if len(syms) != 1:
        return False
    vals = _as_set(parse(answer))
    if None in vals:
        return False
    for v in vals:
        try:
            if not equivalent(lhs.subs(syms[0], v), rhs.subs(syms[0], v)):
                return False
        except (TypeError, ValueError):
            return False
    return True
