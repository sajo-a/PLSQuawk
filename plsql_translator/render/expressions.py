"""Expressions and conditions in English.

Rules
  * Grouping is never lost: a Boolean child with a different operator is
    bracketed; explicit source brackets are kept. Predicates are never reordered.
    Same-operator chains (A AND B AND C) may be listed as bullets, in source order.
  * Only a small, fixed set of built-ins gets an English phrase; anything else
    is shown as written ("unmapped expressions are shown verbatim").
  * `IS NULL` is "has no value", never "is empty/blank".
  * NVL/COALESCE use the second value only when the first is NULL.
"""

from __future__ import annotations

from ..ast import nodes as n
from .labels import SourceLabels

# Not-equal reads "does not equal", never "is not": "is not" sounds as if empty values were
# handled, but a comparison with an empty value is never true.
COMPARISON = {"=": "equals", "<>": "does not equal", "!=": "does not equal", "^=": "does not equal",
              "~=": "does not equal", ">": "is greater than", "<": "is less than", ">=": "is at least", "<=": "is at most"}
ARITH = {"+": "plus", "-": "minus", "*": "multiplied by", "/": "divided by", "||": "followed by",
         "**": "to the power of", "MOD": "modulo"}
PRECEDENCE = {"||": 1, "+": 1, "-": 1, "*": 2, "/": 2, "MOD": 2, "**": 3}
AGGREGATE = {"SUM": "the total of", "MAX": "the highest", "MIN": "the lowest", "AVG": "the average of"}
TRIGGER_PREDICATES = {"INSERTING": "the triggering statement is an insert",
                      "UPDATING": "the triggering statement is an update",
                      "DELETING": "the triggering statement is a delete"}
# Types the renderer can see, so ROUND/TRUNC are phrased only when the value is
# known to be a number (or a date); anything else is shown as written (phrase library GR-021/022).
NUMERIC_TYPES = {"NUMBER", "INTEGER", "INT", "PLS_INTEGER", "BINARY_INTEGER", "NATURAL", "NATURALN", "POSITIVE",
                 "POSITIVEN", "SIGNTYPE", "SIMPLE_INTEGER", "FLOAT", "REAL", "DECIMAL", "DEC", "NUMERIC",
                 "SMALLINT", "BINARY_FLOAT", "BINARY_DOUBLE", "DOUBLE"}
DATE_TYPES = {"DATE", "TIMESTAMP"}
NUMERIC_FUNCS = {"MONTHS_BETWEEN", "FLOOR", "CEIL", "ABS", "AVG", "SUM", "COUNT", "MOD", "LENGTH", "INSTR",
                 "TO_NUMBER", "POWER", "SQRT", "SIGN"}
DATE_FUNCS = {"ADD_MONTHS", "LAST_DAY", "TO_DATE", "NEXT_DAY"}
DATE_NAMES = {"SYSDATE", "CURRENT_DATE", "SYSTIMESTAMP", "LOCALTIMESTAMP", "CURRENT_TIMESTAMP"}
TO_CHAR_DATE_PARTS = {"YYYY": "the year of", "MM": "the month number of", "DD": "the day of the month of"}
TRUNC_DATE_UNITS = {"MM": "month", "MON": "month", "MONTH": "month", "YYYY": "year", "YEAR": "year", "YY": "year"}
# Phrases that end with a suffix ("x rounded to ..."): bracketed when used as an operand, so grouping is kept.
SUFFIX_FUNCS = {"ROUND", "TRUNC", "FLOOR", "CEIL", "MONTHS_BETWEEN", "TO_CHAR", "LPAD", "RPAD", "LTRIM", "RTRIM",
                "SUBSTR", "DBMS_RANDOM.VALUE", "ADD_MONTHS", "LEAST", "GREATEST"}
MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
               "November", "December")
CURSOR_ATTR_SQL = {"ROWCOUNT": "the number of rows affected by the last SQL statement",
                   "FOUND": "the last SQL statement affected at least one row",
                   "NOTFOUND": "the last SQL statement affected no rows",
                   "ISOPEN": "the implicit cursor is open"}


def callee_text(name: n.Name) -> str:
    return name.text.split("(", 1)[0].strip()


class ExpressionRenderer:
    def __init__(self, labels: SourceLabels | None = None):
        self.labels = labels or SourceLabels()
        self.query_renderer = None          # set by the statement renderer (subqueries)
        self.types: dict[str, str] = {}     # variable/parameter name -> "number" | "date", for the current unit

    def begin_unit(self, types: dict[str, str]) -> None:
        self.types = types

    # ------------------------------------------------------------------ values

    def value(self, e: n.Expr | None, *, parent_op: str | None = None) -> str:
        if e is None:
            return ""
        text = self._value(e, parent_op)
        return text

    def _value(self, e: n.Expr, parent_op: str | None) -> str:
        if isinstance(e, n.Literal):
            if e.literal_type == "date":
                return date_literal(e.value) or e.value
            return "NULL" if e.literal_type == "null" else e.value
        if isinstance(e, n.NameReference):
            return self.name(e)
        if isinstance(e, n.BindVariable):
            return e.text
        if isinstance(e, n.FunctionExpression):
            return self.function(e)
        if isinstance(e, n.BinaryExpression):
            return self.binary(e, parent_op)
        if isinstance(e, (n.BooleanExpression, n.ComparisonExpression)) or (
                isinstance(e, n.UnaryExpression) and e.operator in ("NOT", "EXISTS")):
            return self.condition(e)
        if isinstance(e, n.UnaryExpression):
            if e.operator == "-":
                return f"minus {self.value(e.operand, parent_op='unary')}"
            if e.operator == "+":
                return self.value(e.operand)
            return f"{e.operator} {self.value(e.operand)}"
        if isinstance(e, n.CaseExpression):
            return self.case(e)
        if isinstance(e, n.CursorAttribute):
            return self.cursor_attribute(e)
        if isinstance(e, n.SubqueryExpression):
            return f"({self.query_renderer.inline(e.query)})" if self.query_renderer else "(a subquery)"
        if isinstance(e, n.RawExpression):
            return f"`{' '.join(e.text.split())}`"
        return f"`{type(e).__name__}`"

    def name(self, ref: n.NameReference) -> str:
        if ref.classification == "sequence_value":
            seq = ".".join(ref.name.text.split(".")[:-1])
            what = "next" if ref.name.parts[-1] == "NEXTVAL" else "current"
            return f"the {what} value of sequence {seq}"
        if ref.classification in ("column", "column_candidate", "ambiguous"):
            return self.labels.column(ref.relation, ref.name.parts[-1], ref.name.text, ref.span)
        if ref.classification == "collection_method":
            coll = ".".join(ref.name.text.split(".")[:-1])
            phrase = {"COUNT": f"the number of items in {coll}", "FIRST": f"the first index of {coll}",
                      "LAST": f"the last index of {coll}"}.get(ref.name.parts[-1])
            if phrase:
                return phrase
        if ref.name.parts[-2:] == ("DBMS_RANDOM", "VALUE"):
            return "a pseudo-random number from 0 up to (but not including) 1"
        if ref.classification == "builtin" and len(ref.name.parts) == 1:
            phrase = builtin_value(ref.name.parts[0])
            if phrase:
                return phrase
        return ref.name.text

    def function(self, f: n.FunctionExpression) -> str:
        name = callee_text(f.name)
        args = [a.value for a in f.arguments]
        if f.name.parts[-2:] == ("DBMS_RANDOM", "VALUE") and len(args) in (0, 2):
            if not args:
                return "a pseudo-random number from 0 up to (but not including) 1"
            return (f"a pseudo-random number from {self.value(args[0])} up to (but not including) "
                    f"{self.value(args[1])}")
        if f.resolution == "builtin" and len(f.name.parts) == 1:
            phrase = self.builtin_function(f.name.parts[0], args, f)
            if phrase is not None:
                return phrase
        if f.is_collection_access:
            if len(args) == 1:
                return f"item {self._operand(args[0], 'index')} of {name}"
            return f"{name}({', '.join(self.value(a) for a in args)})"
        if f.is_type_constructor:
            return f"a new {name} with {self.arguments(f.arguments)}" if f.arguments else f"an empty {name}"
        if not f.has_parentheses:
            return name
        return f"{self.labels.program_unit(f.name.canonical, name, f.name.span)}({self.arguments(f.arguments)})"

    def arguments(self, args: list[n.Argument]) -> str:
        def one(a):
            v = self.value(a.value)
            v = f"({v})" if ", " in v and not v.startswith("(") and len(args) > 1 else v
            return f"{a.name.lower()} => {v}" if a.name else v
        return ", ".join(one(a) for a in args)

    def builtin_function(self, fname: str, args: list[n.Expr], f: n.FunctionExpression) -> str | None:
        v = self.value
        k = len(args)
        if fname == "TRUNC" and k == 1 and _is_name(args[0], "SYSDATE"):
            return "today's date (time removed)"
        if fname in ("NVL", "COALESCE") and k == 2:
            return f"{v(args[0])}, or {v(args[1])} if {v(args[0])} has no value"
        if fname == "COALESCE" and k > 2:
            return f"the first of {', '.join(v(a) for a in args)} that has a value"
        if fname == "NVL2" and k == 3:
            return f"{v(args[1])} if {v(args[0])} has a value, otherwise {v(args[2])}"
        if fname == "COUNT" and k == 1:
            if isinstance(args[0], n.RawExpression) and args[0].text.strip() == "*" or _is_star(f):
                return "the number of records"
            if f.distinct:
                return f"the number of different {self._subject(args[0])} values"
            return f"the number of records where {v(args[0])} has a value"
        if fname in ("SUM", "AVG") and k == 1 and f.distinct:
            return f"{AGGREGATE[fname]} the different values of {self._subject(args[0])}"
        if fname == "COUNT" and k == 0:
            return "the number of records"
        if fname in AGGREGATE and k == 1:
            return f"{AGGREGATE[fname]} {v(args[0])}"
        if fname == "UPPER" and k == 1:
            return f"{v(args[0])} in upper case"
        if fname == "LOWER" and k == 1:
            return f"{v(args[0])} in lower case"
        if fname == "TRIM" and k == 1:
            return f"{v(args[0])} with leading and trailing spaces removed"
        if fname == "MOD" and k == 2:
            return f"the remainder of {v(args[0])} divided by {v(args[1])}"
        if fname == "TO_CHAR" and k == 1:
            inner = args[0]
            phrased = isinstance(inner, n.FunctionExpression) and ".".join(inner.name.parts[-2:]) in SUFFIX_FUNCS
            return f"{self._subject(inner) if phrased else v(inner)} as text"
        if fname == "DECODE" and k >= 3:
            subject, rest = v(args[0]), args[1:]
            pairs = [f"{v(rest[i + 1])} if {subject} is {v(rest[i])}" for i in range(0, len(rest) - 1, 2)]
            default = v(rest[-1]) if len(rest) % 2 == 1 else "NULL"
            return "(" + "; ".join(pairs) + f"; otherwise {default})"
        if fname in ("SYSDATE", "SYSTIMESTAMP", "USER", "SQLERRM", "SQLCODE") and k == 0:
            return builtin_value(fname)
        return self.library_function(fname, args)

    # ------------------------------------------------------------------ phrase library rules

    def library_function(self, fname: str, args: list[n.Expr]) -> str | None:
        """EXP-037/042-045/052/055/057/058. None = show as written."""
        k = len(args)
        if fname in ("ROUND", "TRUNC") and k in (1, 2):
            kind = self.kind(args[0])
            if kind == "number":
                places = 0 if k == 1 else _int_literal(args[1])
                if places is None:
                    return None
                if fname == "ROUND":
                    if places == 0:
                        return self._suffix(args[0], "rounded to a whole number")
                    if places > 0:
                        return self._suffix(args[0], f"rounded to {places} decimal place{'s' if places > 1 else ''}")
                    return self._suffix(args[0], f"rounded to the nearest {10 ** -places}")
                if places == 0:
                    return self._suffix(args[0], "with the decimal part dropped")
                if places > 0:
                    return self._suffix(args[0], f"cut to {places} decimal place{'s' if places > 1 else ''} "
                                                 "(not rounded)")
                return None
            if kind == "date" and fname == "TRUNC":
                if k == 1:
                    return f"{self._subject(args[0])} (time removed)"
                unit = TRUNC_DATE_UNITS.get(_string_literal(args[1]).upper()) if _string_literal(args[1]) else None
                return f"the first day of the {unit} of {self._subject(args[0])}" if unit else None
            return None
        if fname == "ADD_MONTHS" and k == 2:
            months = _int_literal(args[1])
            if months is None:
                return f"{self._subject(args[0])} plus {self._subject(args[1])} months"
            word = "minus" if months < 0 else "plus"
            return f"{self._subject(args[0])} {word} {abs(months)} month{'' if abs(months) == 1 else 's'}"
        if fname in ("LEAST", "GREATEST") and k >= 2:
            items = [self._subject(a) for a in args]
            listed = " and ".join(items) if k == 2 else ", ".join(items[:-1]) + " and " + items[-1]
            size = {("LEAST", True): "smaller", ("LEAST", False): "smallest",
                    ("GREATEST", True): "larger", ("GREATEST", False): "largest"}[(fname, k == 2)]
            return f"the {size} of {listed}"
        if fname in ("FLOOR", "CEIL") and k == 1:
            return self._suffix(args[0], f"rounded {'down' if fname == 'FLOOR' else 'up'} to a whole number")
        if fname == "MONTHS_BETWEEN" and k == 2:
            return self._months_between(args, note=True)
        if fname == "TO_CHAR" and k == 2:
            mask = _string_literal(args[1])
            if mask is None:
                return None
            part = TO_CHAR_DATE_PARTS.get(mask.upper())
            if part and self.kind(args[0]) == "date":
                return f"{part} {self._subject(args[0])}"
            return f"{self._subject(args[0])} as text in the format {args[1].value}"
        if fname in ("LPAD", "RPAD") and k in (2, 3):
            width = _int_literal(args[1])
            if width is None or width <= 0:
                return None
            pad = f" with {self.value(args[2])}" if k == 3 else ""
            side = "left" if fname == "LPAD" else "right"
            return f"{self._subject(args[0])} as exactly {width} characters, padded on the {side}{pad}"
        if fname in ("LTRIM", "RTRIM") and k in (1, 2):
            end = "leading" if fname == "LTRIM" else "trailing"
            what = "spaces" if k == 1 else f"{self.value(args[1])} characters"
            return f"{self._subject(args[0])} with {end} {what} removed"
        if fname == "SUBSTR" and k in (2, 3):
            start = _int_literal(args[1])
            if start is None or start <= 0:
                return None
            if k == 2:
                return f"{self._subject(args[0])} from position {start} onwards"
            length = self.value(args[2])
            noun = "character" if length == "1" else "characters"
            return f"{length} {noun} of {self._subject(args[0])} starting at position {start}"
        return None

    def _months_between(self, args: list[n.Expr], *, note: bool) -> str:
        text = f"the number of months from {self.value(args[1])} to {self.value(args[0])}"
        return text + " (may include a fraction)" if note else text

    def _subject(self, e: n.Expr) -> str:
        """The value a phrase applies to. Anything longer than one word is bracketed, so the phrase
        clearly covers all of it ("(v_months divided by 12) rounded down ...")."""
        if isinstance(e, n.FunctionExpression) and e.name.parts == ("MONTHS_BETWEEN",) and len(e.arguments) == 2 \
                and e.resolution == "builtin":
            text = self._months_between([a.value for a in e.arguments], note=False)
        else:
            text = self.value(e)
        return text if " " not in text or _wrapped(text) else f"({text})"

    def _suffix(self, e: n.Expr, phrase: str) -> str:
        return f"{self._subject(e)} {phrase}"

    def kind(self, e: n.Expr | None) -> str | None:
        """'number' or 'date' when the source alone shows it; None when unknown."""
        if isinstance(e, n.Literal):
            return {"number": "number", "date": "date", "timestamp": "date"}.get(e.literal_type)
        if isinstance(e, n.UnaryExpression) and e.operator in ("-", "+"):
            return "number" if self.kind(e.operand) == "number" else None
        if isinstance(e, n.BinaryExpression):
            op = e.operator.upper()
            if op in ("*", "/", "MOD", "**"):
                return "number"
            if op in ("+", "-"):
                kinds = (self.kind(e.left), self.kind(e.right))
                if kinds == ("number", "number") or (op == "-" and kinds == ("date", "date")):
                    return "number"
                if kinds[0] == "date" and kinds[1] == "number" or op == "+" and kinds == ("number", "date"):
                    return "date"
            return None
        if isinstance(e, n.NameReference):
            parts = e.name.parts
            if parts[-2:] == ("DBMS_RANDOM", "VALUE"):
                return "number"
            if e.classification == "collection_method" and parts[-1] == "COUNT":
                return "number"
            if len(parts) == 1:
                if e.classification == "builtin" and parts[0] in DATE_NAMES:
                    return "date"
                # "ambiguous": a declared variable used inside SQL, where a column of the same name would win.
                # Its declared type is still the best evidence.
                if e.classification in ("variable", "parameter", "constant", "ambiguous"):
                    return self.types.get(parts[0])
            return None
        if isinstance(e, n.FunctionExpression):
            parts = e.name.parts
            if parts[-2:] == ("DBMS_RANDOM", "VALUE"):
                return "number"
            if e.resolution != "builtin" or len(parts) != 1:
                return None
            fname = parts[0]
            if fname in NUMERIC_FUNCS:
                return "number"
            if fname in DATE_FUNCS or fname in DATE_NAMES:
                return "date"
            if fname in ("ROUND", "TRUNC") and e.arguments:
                return self.kind(e.arguments[0].value)
            if fname in ("LEAST", "GREATEST") and e.arguments:
                kinds = {self.kind(a.value) for a in e.arguments}
                return kinds.pop() if len(kinds) == 1 else None
        return None

    def binary(self, b: n.BinaryExpression, parent_op: str | None) -> str:
        op = b.operator.upper()
        left = self._operand(b.left, op)
        right = self._operand(b.right, op)
        if isinstance(b.right, n.BinaryExpression) and not b.right.parenthesized \
                and PRECEDENCE.get(b.right.operator.upper(), 9) <= PRECEDENCE.get(op, 9):
            right = f"({right})"
        text = f"{left} {ARITH.get(op, op)} {right}"
        if b.parenthesized and parent_op is not None:
            return f"({text})"
        return text

    def _operand(self, e: n.Expr, op: str) -> str:
        text = self.value(e, parent_op=op)
        if isinstance(e, n.FunctionExpression) and ".".join(e.name.parts[-2:]) in SUFFIX_FUNCS \
                and not (e.name.parts == ("TO_CHAR",) and len(e.arguments) < 2) \
                and not _wrapped(text) and not text.lower().startswith(callee_text(e.name).lower() + "("):
            return f"({text})"      # a library phrase used inside a calculation: keep the grouping
        return text

    def case(self, c: n.CaseExpression) -> str:
        parts = []
        for when, then in c.whens:
            cond = f"{self.value(c.subject)} is {self.value(when)}" if c.subject is not None else self.condition(when)
            parts.append(f"if {cond}: {self.value(then)}")
        if c.else_value is not None:
            parts.append(f"otherwise {self.value(c.else_value)}")
        else:
            parts.append("otherwise NULL")
        return "(" + "; ".join(parts) + ")"

    def cursor_attribute(self, c: n.CursorAttribute) -> str:
        if c.cursor == "SQL":
            return CURSOR_ATTR_SQL.get(c.attribute, f"SQL%{c.attribute}")
        cur = c.cursor.lower()
        return {"NOTFOUND": f"the last fetch from cursor {cur} returned no row",
                "FOUND": f"the last fetch from cursor {cur} returned a row",
                "ROWCOUNT": f"the number of rows fetched from cursor {cur} so far",
                "ISOPEN": f"cursor {cur} is open"}.get(c.attribute, f"{cur}%{c.attribute}")

    # ------------------------------------------------------------------ conditions

    def condition(self, e: n.Expr, *, parent: str | None = None) -> str:
        if isinstance(e, n.BooleanExpression):
            op = e.operator.upper()
            text = f"{self.condition(e.left, parent=op)} {op.lower()} {self.condition(e.right, parent=op)}"
            if parent is not None and (parent != op or e.parenthesized):
                return f"({text})"
            if parent is None and e.parenthesized:
                return text
            return text
        if isinstance(e, n.ComparisonExpression):
            return self.comparison(e)
        if isinstance(e, n.UnaryExpression) and e.operator == "NOT":
            inner = self.condition(e.operand, parent="NOT")
            return f"not {inner}" if inner.startswith("(") else f"not ({inner})"
        if isinstance(e, n.UnaryExpression) and e.operator == "EXISTS":
            q = e.operand.query if isinstance(e.operand, n.SubqueryExpression) else None
            if q is not None and self.query_renderer:
                return f"a record exists {self.query_renderer.exists_phrase(q)}"
            return f"EXISTS {self.value(e.operand)}"
        if isinstance(e, n.FunctionExpression) and e.resolution == "builtin" and e.name.parts == ("UPDATING",):
            cols = ", ".join(self.value(a.value) for a in e.arguments)
            return f"the triggering statement is an update{' of ' + cols if cols else ''}"
        if isinstance(e, n.NameReference) and e.name.parts[0] in TRIGGER_PREDICATES and len(e.name.parts) == 1:
            return TRIGGER_PREDICATES[e.name.parts[0]]
        text = self.value(e)
        if e.parenthesized and parent is not None:
            return f"({text})"
        return text

    def comparison(self, c: n.ComparisonExpression) -> str:
        op = " ".join(c.operator.upper().split())
        left = self.value(c.left)
        r = [self.value(x) for x in c.right]
        if op in COMPARISON and len(r) == 1:
            if isinstance(c.right[0], n.SubqueryExpression) and self.query_renderer:
                return f"{left} {COMPARISON[op]} the {self.query_renderer.values_phrase(c.right[0].query, single=True)}"
            return f"{left} {COMPARISON[op]} {self._status(c.left, c.right[0], r[0])}"
        if op == "IS NULL":
            return f"{left} has no value"
        if op == "IS NOT NULL":
            return f"{left} has a value"
        if op in ("IN", "NOT IN"):
            neg = "is not" if op == "NOT IN" else "is"
            if len(c.right) == 1 and isinstance(c.right[0], n.SubqueryExpression) and self.query_renderer:
                return f"{left} {neg} one of the {self.query_renderer.values_phrase(c.right[0].query)}"
            vals = [self._status(c.left, x, s) for x, s in zip(c.right, r)]
            return f"{left} {neg} one of ({', '.join(vals)})"
        if op in ("BETWEEN", "NOT BETWEEN") and len(r) == 2:
            neg = "is not" if op.startswith("NOT") else "is"
            return f"{left} {neg} between {r[0]} and {r[1]} (inclusive)"
        if op in ("LIKE", "NOT LIKE") and r:
            negated = op.startswith("NOT")
            if len(r) == 1:
                phrase = _like_phrase(c.right[0], negated)
                if phrase:
                    return f"{left} {phrase}"
            escape = f" (escape character {r[1]})" if len(r) > 1 else ""      # was once dropped
            return f"{left} {'does not match' if negated else 'matches'} the pattern {r[0]}{escape}"
        return f"{left} {op} {', '.join(r)}".strip()

    def _status(self, column_expr: n.Expr, value_expr: n.Expr, rendered: str) -> str:
        if isinstance(value_expr, n.Literal) and isinstance(column_expr, n.NameReference) \
                and column_expr.classification in ("column", "column_candidate"):
            return self.labels.status_value(column_expr.relation, column_expr.name.parts[-1], rendered,
                                            value_expr.span)
        return rendered

    def condition_lines(self, e: n.Expr, indent: str = "") -> list[str]:
        """A long same-operator chain as bullets (source order kept); otherwise one line."""
        if isinstance(e, n.BooleanExpression):
            chain = _chain(e, e.operator.upper())
            text = self.condition(e)
            if len(chain) >= 3 and len(text) > 100:
                head = "all of the following are true:" if e.operator.upper() == "AND" else \
                       "at least one of the following is true:"
                lines = [head]
                for part in chain:
                    if isinstance(part, n.BooleanExpression):
                        sub = self.condition_lines(part, indent + "  ")
                        lines.append(f"{indent}  - {sub[0]}")
                        lines.extend(sub[1:])
                    else:
                        lines.append(f"{indent}  - {self.condition(part, parent=e.operator.upper())}")
                return lines
        return [self.condition(e)]


def _chain(e: n.Expr, op: str) -> list[n.Expr]:
    if isinstance(e, n.BooleanExpression) and e.operator.upper() == op and not e.parenthesized:
        return [*_chain(e.left, op), *_chain(e.right, op)]
    if isinstance(e, n.BooleanExpression) and e.operator.upper() == op and e.parenthesized:
        # explicitly bracketed same-operator group: keep as one item
        return [e]
    return [e]


def _like_phrase(pattern: n.Expr, negated: bool) -> str | None:
    """EXP-012/013/014: 'X%' starts with, '%X' ends with, '%X%' contains. Only for a pattern written in the code
    with no _ and % only at the ends; anything else keeps "matches the pattern"."""
    body = _string_literal(pattern)
    if body is None or "_" in body:
        return None
    lead, trail = body.startswith("%"), body.endswith("%")
    core = body[1 if lead else 0:len(body) - 1 if trail else len(body)]
    if not (lead or trail) or not core or "%" in core:
        return None
    verb = {(True, True): "contain", (False, True): "start with", (True, False): "end with"}[(lead, trail)]
    if negated:
        return f"does not {verb} '{core}'"
    return {"contain": "contains", "start with": "starts with", "end with": "ends with"}[verb] + f" '{core}'"


def _wrapped(text: str) -> bool:
    """True when one pair of brackets encloses the whole text: "(a plus b)", not "(a) plus (b)"."""
    if not (text.startswith("(") and text.endswith(")")):
        return False
    depth = 0
    for i, ch in enumerate(text):
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0 and i < len(text) - 1:
            return False
    return True


def _string_literal(e: n.Expr | None) -> str | None:
    """The text inside a plain quoted string literal ('abc' -> abc), else None."""
    if isinstance(e, n.Literal) and e.literal_type == "string" and len(e.value) >= 2 \
            and e.value[0] == "'" and e.value[-1] == "'":
        return e.value[1:-1]
    return None


def _int_literal(e: n.Expr | None) -> int | None:
    if isinstance(e, n.Literal) and e.literal_type == "number" and e.value.lstrip("-").isdigit():
        return int(e.value)
    if isinstance(e, n.UnaryExpression) and e.operator == "-" and isinstance(e.operand, n.Literal) \
            and e.operand.literal_type == "number" and e.operand.value.isdigit():
        return -int(e.operand.value)
    return None


def _is_name(e: n.Expr, canonical: str) -> bool:
    return (isinstance(e, n.NameReference) and e.name.parts == (canonical,)) or (
        isinstance(e, n.FunctionExpression) and e.name.parts == (canonical,) and not e.arguments)


def _is_star(f: n.FunctionExpression) -> bool:
    return "(*)" in f.name.text.replace(" ", "")


def date_literal(text: str) -> str | None:
    """DATE '2026-11-01' -> 1 November 2026. None when the text is not a plain date literal."""
    import re
    m = re.fullmatch(r"DATE\s*'(\d{4})-(\d{1,2})-(\d{1,2})'", text.strip(), re.IGNORECASE)
    if not m:
        return None
    year, month, day = (int(x) for x in m.groups())
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        return None
    return f"{day} {MONTH_NAMES[month - 1]} {year}"


def builtin_value(name: str) -> str | None:
    return {"SYSDATE": "the current date and time", "SYSTIMESTAMP": "the current timestamp",
            "CURRENT_DATE": "the current date and time (session time zone)", "USER": "the current database user",
            "SQLERRM": "the current error message", "SQLCODE": "the current error code",
            "ROWNUM": "the row number"}.get(name)
