"""Safe, pure-Python recursive-descent parser for Lua SavedVariables files.

Only data is parsed: tables, strings, numbers, booleans and nil. No Lua code is
ever executed (no eval, no embedded interpreter). Function calls, concatenation
or other expressions raise LuaParseError.
"""
from __future__ import annotations

import math
import re
from typing import Any


class LuaParseError(ValueError):
    pass


class LuaTable(dict):
    """A Lua table. The array part lives under integer keys 1..n (Lua indexing);
    the hash part under string / number keys. array() returns the array part."""

    def array(self) -> list:
        out = []
        i = 1
        while i in self:
            out.append(self[i])
            i += 1
        return out

    def to_plain(self) -> Any:
        arr = self.array()
        if arr and len(arr) == len(self):
            return [_plain(v) for v in arr]
        return {str(k): _plain(v) for k, v in self.items()}


def _plain(v: Any) -> Any:
    return v.to_plain() if isinstance(v, LuaTable) else v


_NUM_RE = re.compile(r"(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)")
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LONG_OPEN_RE = re.compile(r"\[(=*)\[")
_ESCAPES = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
            "\\": "\\", '"': '"', "'": "'", "\n": "\n"}


class _Parser:
    def __init__(self, text: str):
        self.s = text
        self.i = 0
        self.n = len(text)
        self.depth = 0

    def skip(self) -> None:
        s, n = self.s, self.n
        while self.i < n:
            c = s[self.i]
            if c in " \t\r\n\f\v":
                self.i += 1
            elif s.startswith("--", self.i):
                m = _LONG_OPEN_RE.match(s, self.i + 2)
                if m:  # long comment --[[ ... ]]
                    close = "]" + m.group(1) + "]"
                    end = s.find(close, m.end())
                    self.i = n if end < 0 else end + len(close)
                else:
                    end = s.find("\n", self.i)
                    self.i = n if end < 0 else end + 1
            else:
                return

    def err(self, what: str) -> LuaParseError:
        line = self.s.count("\n", 0, self.i) + 1
        snippet = self.s[self.i:self.i + 30].replace("\n", "\\n")
        return LuaParseError(f"{what} at line {line}: {snippet!r}")

    def expect(self, ch: str) -> None:
        self.skip()
        if self.i >= self.n or self.s[self.i] != ch:
            raise self.err(f"expected {ch!r}")
        self.i += 1

    def value(self) -> Any:
        self.skip()
        if self.i >= self.n:
            raise self.err("unexpected end of input")
        c = self.s[self.i]
        if c == "{":
            return self.table()
        if c in "\"'":
            return self.short_string()
        if c == "[" and _LONG_OPEN_RE.match(self.s, self.i):
            return self.long_string()
        if c == "-" or c.isdigit() or (c == "." and self.i + 1 < self.n and self.s[self.i + 1].isdigit()):
            return self.number()
        m = _NAME_RE.match(self.s, self.i)
        if m:
            word = m.group(0)
            self.i = m.end()
            if word == "true":
                return True
            if word == "false":
                return False
            if word == "nil":
                return None
            raise self.err(f"unsupported identifier {word!r} (only data is allowed)")
        raise self.err("unexpected character")

    def number(self) -> Any:
        sign = 1
        if self.s[self.i] == "-":
            sign = -1
            self.i += 1
            self.skip()
        m = _NUM_RE.match(self.s, self.i)
        if not m:
            raise self.err("bad number")
        raw = m.group(0)
        self.i = m.end()
        if raw[:2].lower() == "0x":
            return sign * int(raw, 16)
        if any(ch in raw for ch in ".eE"):
            v = float(raw)
            if math.isnan(v) or math.isinf(v):
                return None
            return sign * v
        return sign * int(raw)

    def short_string(self) -> str:
        quote = self.s[self.i]
        self.i += 1
        out = []
        s, n = self.s, self.n
        while self.i < n:
            c = s[self.i]
            if c == quote:
                self.i += 1
                return "".join(out)
            if c == "\n":
                raise self.err("newline in string")
            if c == "\\":
                self.i += 1
                if self.i >= n:
                    break
                e = s[self.i]
                if e in _ESCAPES:
                    out.append(_ESCAPES[e])
                    self.i += 1
                elif e == "\r":
                    self.i += 1
                    if self.i < n and s[self.i] == "\n":
                        self.i += 1
                    out.append("\n")
                elif e.isdigit():
                    j = self.i
                    while j < n and j < self.i + 3 and s[j].isdigit():
                        j += 1
                    out.append(chr(int(s[self.i:j])))
                    self.i = j
                elif e == "x":
                    out.append(chr(int(s[self.i + 1:self.i + 3], 16)))
                    self.i += 3
                elif e == "z":
                    self.i += 1
                    while self.i < n and s[self.i] in " \t\r\n":
                        self.i += 1
                else:
                    out.append(e)
                    self.i += 1
                continue
            out.append(c)
            self.i += 1
        raise self.err("unterminated string")

    def long_string(self) -> str:
        m = _LONG_OPEN_RE.match(self.s, self.i)
        close = "]" + m.group(1) + "]"
        start = m.end()
        if self.s.startswith("\n", start):
            start += 1
        end = self.s.find(close, start)
        if end < 0:
            raise self.err("unterminated long string")
        self.i = end + len(close)
        return self.s[start:end]

    def table(self) -> LuaTable:
        self.depth += 1
        if self.depth > 200:
            raise self.err("table nesting too deep")
        self.i += 1  # consume '{'
        t = LuaTable()
        idx = 1
        while True:
            self.skip()
            if self.i >= self.n:
                raise self.err("unterminated table")
            c = self.s[self.i]
            if c == "}":
                self.i += 1
                break
            if c == "[" and not _LONG_OPEN_RE.match(self.s, self.i):
                self.i += 1
                key = self.value()
                self.expect("]")
                self.expect("=")
                val = self.value()
                if isinstance(key, float) and key.is_integer():
                    key = int(key)
                if key is not None and not isinstance(key, (dict, list)):
                    t[key] = val
                self._sep()
                continue
            m = _NAME_RE.match(self.s, self.i)
            if m:
                save = self.i
                name = m.group(0)
                self.i = m.end()
                self.skip()
                if self.i < self.n and self.s[self.i] == "=" and not self.s.startswith("==", self.i):
                    self.i += 1
                    t[name] = self.value()
                    self._sep()
                    continue
                self.i = save  # bare identifier value (true/false/nil): positional
            val = self.value()
            t[idx] = val
            idx += 1
            self._sep()
        self.depth -= 1
        return t

    def _sep(self) -> None:
        self.skip()
        if self.i < self.n and self.s[self.i] in ",;":
            self.i += 1


_ASSIGN_RE = re.compile(r"(?:^|\n)[ \t]*([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(?!=)[ \t]*")


def parse_lua_value(text: str) -> Any:
    return _Parser(text).value()


def parse_saved_variables(text: str) -> dict[str, Any]:
    """Return {global_name: value} for every top-level Name = value assignment."""
    out: dict[str, Any] = {}
    pos = 0
    while True:
        m = _ASSIGN_RE.search(text, pos)
        if not m:
            break
        line_start = text.rfind("\n", 0, m.start(1)) + 1
        if "--" in text[line_start:m.start(1)]:
            pos = m.end()
            continue
        p = _Parser(text)
        p.i = m.end()
        try:
            out[m.group(1)] = p.value()
            pos = max(p.i, m.end())
        except LuaParseError:
            pos = m.end()
    return out
