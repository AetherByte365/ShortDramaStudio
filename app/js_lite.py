# -*- coding: utf-8 -*-
"""极简 JavaScript 数据字面量求值器（仅用于解析网页内嵌的 __NUXT__ 等数据载荷）。

支持：
- 字符串（单/双引号、转义）、数字、true/false/null
- 对象/数组字面量、标识符引用、成员/下标访问
- 一元/二元运算（+ - * / % ! && || == != === !==）
- (function(a,b,...){ 赋值语句; return ...; })(参数...) 形式的数据函数

它不是通用 JS 引擎，遇到不支持的语法会抛 ValueError，由调用方降级处理。
"""
from __future__ import annotations

import re
from typing import Any


class JSEvalError(ValueError):
    pass


_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+) |
    (?P<comment>//[^\n]*|/\*.*?\*/) |
    (?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*') |
    (?P<number>0[xX][0-9a-fA-F]+|\d+\.\d+|\d+) |
    (?P<ident>[A-Za-z_$][\w$]*) |
    (?P<punct>\+\+|--|===|!==|==|!=|<=|>=|&&|\|\||=>|[-+*/%(){}\[\]:,.;=?<>!&|~^])
    """,
    re.VERBOSE | re.DOTALL,
)


def _decode_string(raw: str) -> str:
    body = raw[1:-1]
    out: list[str] = []
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        esc = body[i]
        i += 1
        if esc == "n":
            out.append("\n")
        elif esc == "r":
            out.append("\r")
        elif esc == "t":
            out.append("\t")
        elif esc == "b":
            out.append("\b")
        elif esc == "f":
            out.append("\f")
        elif esc == "v":
            out.append("\v")
        elif esc == "0":
            out.append("\0")
        elif esc == "x" and i + 2 <= n:
            try:
                out.append(chr(int(body[i:i + 2], 16)))
                i += 2
            except ValueError:
                out.append("x")
        elif esc == "u":
            if i < n and body[i] == "{":
                end = body.find("}", i)
                if end > 0:
                    try:
                        out.append(chr(int(body[i + 1:end], 16)))
                    except ValueError:
                        pass
                    i = end + 1
                    continue
            if i + 4 <= n:
                try:
                    out.append(chr(int(body[i:i + 4], 16)))
                    i += 4
                    continue
                except ValueError:
                    pass
            out.append("u")
        elif esc in ("/", "\\", '"', "'"):
            out.append(esc)
        else:
            out.append(esc)
    return "".join(out)


class _Token:
    __slots__ = ("kind", "value")

    def __init__(self, kind: str, value: Any):
        self.kind = kind
        self.value = value

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"Tok({self.kind},{self.value!r})"


def _tokenize(src: str) -> list[_Token]:
    tokens: list[_Token] = []
    pos = 0
    n = len(src)
    while pos < n:
        m = _TOKEN_RE.match(src, pos)
        if not m:
            # 跳过未知字符，避免整段解析中断
            pos += 1
            continue
        pos = m.end()
        kind = m.lastgroup or ""
        if kind in ("ws", "comment"):
            continue
        raw = m.group(0)
        if kind == "string":
            tokens.append(_Token("string", _decode_string(raw)))
        elif kind == "number":
            try:
                val: Any = int(raw, 16) if raw.lower().startswith("0x") else (
                    float(raw) if "." in raw else int(raw)
                )
            except ValueError:
                val = 0
            tokens.append(_Token("number", val))
        elif kind == "ident":
            tokens.append(_Token("ident", raw))
        else:
            tokens.append(_Token("punct", raw))
    return tokens


class _Undefined:
    def __repr__(self) -> str:
        return "undefined"


UNDEFINED = _Undefined()


class _Builtin:
    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name


def _call_builtin(name: str, args: list[Any]) -> Any:
    if name == "Array":
        if len(args) == 1 and isinstance(args[0], (int, float)):
            return [None] * int(args[0])
        return list(args)
    if name == "Object":
        return args[0] if args and isinstance(args[0], dict) else {}
    if name == "String":
        return _js_str(args[0]) if args else ""
    if name == "Number":
        v = _to_num(args[0]) if args else 0
        return int(v) if isinstance(v, float) and v.is_integer() else v
    if name == "Boolean":
        return _truthy(args[0]) if args else False
    if name == "parseInt":
        try:
            return int(float(str(args[0]).strip()))
        except (ValueError, TypeError, IndexError):
            return 0
    if name == "parseFloat":
        try:
            return float(str(args[0]).strip())
        except (ValueError, TypeError, IndexError):
            return 0
    return None


class _Ref:
    """可赋值的引用（变量 / 成员 / 下标）。"""

    __slots__ = ("container", "key", "setter")

    def __init__(self, container: Any = None, key: Any = None, setter=None):
        self.container = container
        self.key = key
        self.setter = setter

    def get(self) -> Any:
        if self.setter is not None and self.container is None:
            return UNDEFINED
        if self.container is None:
            return UNDEFINED
        try:
            if isinstance(self.container, dict):
                return self.container.get(self.key, UNDEFINED)
            if isinstance(self.container, (list, tuple)) and isinstance(self.key, int):
                if 0 <= self.key < len(self.container):
                    return self.container[self.key]
                return UNDEFINED
        except Exception:  # noqa: BLE001
            return UNDEFINED
        return UNDEFINED

    def set(self, value: Any) -> Any:
        if self.setter is not None:
            self.setter(value)
            return value
        c, k = self.container, self.key
        if isinstance(c, dict):
            c[k] = value
        elif isinstance(c, list) and isinstance(k, int):
            while len(c) <= k:
                c.append(None)
            c[k] = value
        return value


class _Evaluator:
    def __init__(self, tokens: list[_Token], env: dict[str, Any] | None = None):
        self.toks = tokens
        self.i = 0
        self.env: dict[str, Any] = env if env is not None else {}

    # ------------------------------------------------------------------ 基础
    def peek(self, off: int = 0) -> _Token | None:
        idx = self.i + off
        return self.toks[idx] if 0 <= idx < len(self.toks) else None

    def at_punct(self, *vals: str) -> bool:
        t = self.peek()
        return bool(t and t.kind == "punct" and t.value in vals)

    def at_ident(self, *vals: str) -> bool:
        t = self.peek()
        return bool(t and t.kind == "ident" and t.value in vals)

    def eat_punct(self, val: str) -> bool:
        if self.at_punct(val):
            self.i += 1
            return True
        return False

    def expect_punct(self, val: str) -> None:
        if not self.eat_punct(val):
            raise JSEvalError(f"期望 {val}，得到 {self.peek()!r}")

    def eat_ident(self, val: str) -> bool:
        if self.at_ident(val):
            self.i += 1
            return True
        return False

    # ------------------------------------------------------------------ 入口
    def eval_program(self) -> Any:
        if not self.at_punct("("):
            return self.parse_expr()
        save = self.i
        self.i += 1
        if self.eat_ident("function"):
            fn = self.parse_function_rest()
            self.eat_punct(")")  # 兼容 (function(){...}) 写法
            if self.eat_punct("("):
                # 立即调用 (function(...){...})(args) 或 (function(...){...}(args))
                args: list[Any] = []
                if not self.at_punct(")"):
                    while True:
                        args.append(self.parse_expr())
                        if not self.eat_punct(","):
                            break
                self.expect_punct(")")
                self.eat_punct(")")
                return self.call_function(fn, args)
            return fn
        self.i = save
        return self.parse_expr()

    # ------------------------------------------------------------------ 函数
    def parse_function_rest(self) -> dict:
        self.expect_punct("(")
        params: list[str] = []
        if not self.at_punct(")"):
            while True:
                t = self.peek()
                if t and t.kind == "ident":
                    params.append(t.value)
                    self.i += 1
                if not self.eat_punct(","):
                    break
        self.expect_punct(")")
        self.expect_punct("{")
        body_start = self.i
        depth = 1
        while self.i < len(self.toks):
            t = self.peek()
            if t and t.kind == "punct":
                if t.value == "{":
                    depth += 1
                elif t.value == "}":
                    depth -= 1
                    if depth == 0:
                        body_end = self.i
                        self.i += 1
                        return {"params": params, "body": self.toks[body_start:body_end]}
            self.i += 1
        raise JSEvalError("函数体未闭合")

    def call_function(self, fn: dict, args: list[Any]) -> Any:
        env: dict[str, Any] = {}
        for idx, name in enumerate(fn.get("params") or []):
            env[name] = args[idx] if idx < len(args) else UNDEFINED
        body_tokens = fn.get("body") or []
        # 预扫描：把 `x.y = ...` / `x[0] = ...` 左侧的根变量初始化为容器
        self._preinit_lhs(body_tokens, env)
        sub = _Evaluator(body_tokens, env)
        result = sub.exec_block()
        return None if result is UNDEFINED else result

    @staticmethod
    def _preinit_lhs(tokens: list[_Token], env: dict[str, Any]) -> None:
        depth = 0
        i = 0
        n = len(tokens)
        while i < n:
            t = tokens[i]
            if t.kind == "punct":
                if t.value in "([{":
                    depth += 1
                elif t.value in ")]}":
                    depth = max(0, depth - 1)
                i += 1
                continue
            if (t.kind == "ident" and t.value not in ("if", "for", "while", "return", "function")
                    and t.value not in env):
                # 匹配 IDENT ( '.' ident | '[' ... ']' )+ '='
                j = i + 1
                if j < n and tokens[j].kind == "punct" and tokens[j].value in (".", "["):
                    k = j
                    while k < n:
                        tk = tokens[k]
                        if tk.kind == "punct" and tk.value == ".":
                            k += 2
                        elif tk.kind == "punct" and tk.value == "[":
                            d = 1
                            k += 1
                            while k < n and d:
                                if tokens[k].kind == "punct" and tokens[k].value == "[":
                                    d += 1
                                elif tokens[k].kind == "punct" and tokens[k].value == "]":
                                    d -= 1
                                k += 1
                        else:
                            break
                    if k < n and tokens[k].kind == "punct" and tokens[k].value == "=":
                        first = tokens[j].value
                        if first == ".":
                            env[t.value] = {}
                        elif first == "[":
                            # 若下标是数字则用 list，否则 dict
                            nxt = tokens[j + 1] if j + 1 < n else None
                            env[t.value] = [] if (nxt and nxt.kind == "number") else {}
            i += 1

    # ------------------------------------------------------------------ 语句
    def exec_block(self) -> Any:
        result: Any = UNDEFINED
        guard = 0
        while self.i < len(self.toks):
            guard += 1
            if guard > 1_000_000:
                break
            if self.eat_punct(";"):
                continue
            if self.at_punct("}"):
                break
            if self.eat_ident("return"):
                if self.at_punct(";", "}"):
                    return UNDEFINED
                try:
                    return self.parse_expr()
                except JSEvalError:
                    return result
            if self.at_ident("var", "let", "const"):
                self.i += 1
            try:
                ref = self.parse_ref_expr()
                if self.eat_punct("="):
                    val = self.parse_expr()
                    if isinstance(ref, _Ref):
                        ref.set(val)
                    result = val
                elif self.eat_punct(";"):
                    continue
                else:
                    # 其他语句：跳到分号或块边界
                    self.skip_statement()
            except JSEvalError:
                self.skip_statement()
        return result

    def skip_statement(self) -> None:
        depth = 0
        while self.i < len(self.toks):
            t = self.peek()
            if t is None:
                return
            if t.kind == "punct":
                if t.value in "([{":
                    depth += 1
                elif t.value in ")]}":
                    if depth == 0 and t.value == "}":
                        return
                    depth = max(0, depth - 1)
                elif t.value == ";" and depth == 0:
                    self.i += 1
                    return
            self.i += 1

    # ------------------------------------------------------------------ 表达式
    def parse_expr(self) -> Any:
        return self.parse_conditional()

    def parse_conditional(self) -> Any:
        cond = self.parse_binary(0)
        if self.eat_punct("?"):
            a = self.parse_expr()
            self.expect_punct(":")
            b = self.parse_expr()
            return a if _truthy(cond) else b
        return cond

    _BIN_PREC = {
        "||": 1, "&&": 2,
        "==": 3, "!=": 3, "===": 3, "!==": 3,
        "<": 4, ">": 4, "<=": 4, ">=": 4,
        "+": 5, "-": 5,
        "*": 6, "/": 6, "%": 6,
    }

    def parse_binary(self, min_prec: int) -> Any:
        left = self.parse_unary()
        while True:
            t = self.peek()
            if not t or t.kind != "punct":
                break
            prec = self._BIN_PREC.get(t.value)
            if prec is None or prec < min_prec:
                break
            op = t.value
            self.i += 1
            right = self.parse_binary(prec + 1)
            left = _binary(op, left, right)
        return left

    def parse_unary(self) -> Any:
        if self.at_punct("!"):
            self.i += 1
            return not _truthy(self.parse_unary())
        if self.at_punct("-"):
            self.i += 1
            v = self.parse_unary()
            try:
                return -v
            except TypeError:
                return 0
        if self.at_punct("+"):
            self.i += 1
            v = self.parse_unary()
            try:
                return +v
            except TypeError:
                return 0
        if self.eat_ident("void"):
            self.parse_unary()
            return UNDEFINED
        if self.eat_ident("typeof"):
            v = self.parse_unary()
            if v is UNDEFINED:
                return "undefined"
            if v is None:
                return "object"
            if isinstance(v, bool):
                return "boolean"
            if isinstance(v, (int, float)):
                return "number"
            if isinstance(v, str):
                return "string"
            return "object"
        return self.parse_postfix()

    def parse_postfix(self) -> Any:
        ref = self.parse_ref_expr()
        val = ref.get() if isinstance(ref, _Ref) else ref
        # 内置构造器/函数调用
        while self.at_punct("(") and isinstance(val, _Builtin):
            self.i += 1
            args: list[Any] = []
            if not self.at_punct(")"):
                while True:
                    a = self.parse_expr()
                    if isinstance(a, _Ref):
                        a = a.get()
                    args.append(None if a is UNDEFINED else a)
                    if not self.eat_punct(","):
                        break
            self.expect_punct(")")
            val = _call_builtin(val.name, args)
        # 调用
        while self.at_punct("(") and isinstance(val, dict) and "params" in val and "body" in val:
            self.i += 1
            args = []
            if not self.at_punct(")"):
                while True:
                    args.append(self.parse_expr())
                    if not self.eat_punct(","):
                        break
            self.expect_punct(")")
            val = self.call_function(val, args)
        return val

    def parse_ref_expr(self) -> Any:
        t = self.peek()
        if t is None:
            raise JSEvalError("表达式意外结束")
        if t.kind == "punct" and t.value == "(":
            self.i += 1
            val = self.parse_expr()
            self.expect_punct(")")
            return val
        if t.kind == "punct" and t.value == "[":
            return self.parse_array()
        if t.kind == "punct" and t.value == "{":
            return self.parse_object()
        if t.kind == "string":
            self.i += 1
            return t.value
        if t.kind == "number":
            self.i += 1
            return t.value
        if t.kind == "ident":
            self.i += 1
            name = t.value
            if name == "true":
                return True
            if name == "false":
                return False
            if name in ("null", "undefined"):
                return None if name == "null" else UNDEFINED
            if name == "NaN":
                return float("nan")
            if name == "Infinity":
                return float("inf")
            if name in ("Array", "Object", "String", "Number", "Boolean", "parseInt", "parseFloat"):
                return _Builtin(name)
            ref = _EnvRef(self.env, name)
            return self._postfix_from(ref)

    def _postfix_from(self, ref: Any) -> Any:
        while True:
            if self.eat_punct("."):
                t = self.peek()
                if t is None:
                    return ref
                self.i += 1
                key = t.value
                container = ref.get() if isinstance(ref, _Ref) else ref
                if container is UNDEFINED or container is None:
                    # 链式读取：返回未定义，但在赋值时才需要容器
                    ref = _ChainRef(ref, key)
                else:
                    ref = _Ref(container, key)
            elif self.at_punct("["):
                self.i += 1
                key = self.parse_expr()
                self.expect_punct("]")
                container = ref.get() if isinstance(ref, _Ref) else ref
                if container is UNDEFINED or container is None:
                    ref = _ChainRef(ref, key)
                else:
                    ref = _Ref(container, key)
            else:
                break
        return ref

    def parse_array(self) -> list:
        self.expect_punct("[")
        out: list[Any] = []
        if self.eat_punct("]"):
            return out
        while True:
            if self.at_punct("]"):
                self.i += 1
                break
            if self.at_punct(","):
                out.append(None)
                self.i += 1
                continue
            val = self.parse_expr()
            if isinstance(val, _Ref):
                val = val.get()
            if val is UNDEFINED:
                val = None
            out.append(val)
            if self.eat_punct(","):
                if self.at_punct("]"):
                    self.i += 1
                    break
                continue
            self.expect_punct("]")
            break
        return out

    def parse_object(self) -> dict:
        self.expect_punct("{")
        out: dict[str, Any] = {}
        if self.eat_punct("}"):
            return out
        while True:
            if self.at_punct("}"):
                self.i += 1
                break
            t = self.peek()
            if t is None:
                break
            # 计算属性名
            if t.kind == "punct" and t.value == "[":
                self.i += 1
                key_val = self.parse_expr()
                self.expect_punct("]")
                key = str(key_val.get() if isinstance(key_val, _Ref) else key_val)
            else:
                self.i += 1
                key = str(t.value)
            if self.eat_punct(":"):
                val = self.parse_expr()
                if isinstance(val, _Ref):
                    val = val.get()
                if val is UNDEFINED:
                    val = None
                out[key] = val
            else:
                # 简写 {a} 或方法（跳过函数体）
                if t.kind == "ident":
                    v = self.env.get(key, UNDEFINED)
                    out[key] = None if v is UNDEFINED else v
                if self.at_punct("("):
                    # 跳过方法参数和函数体
                    depth = 0
                    while self.i < len(self.toks):
                        tk = self.peek()
                        if tk and tk.kind == "punct":
                            if tk.value == "(":
                                depth += 1
                            elif tk.value == ")":
                                depth -= 1
                                if depth == 0:
                                    self.i += 1
                                    break
                        self.i += 1
                    if self.eat_punct("{"):
                        depth = 1
                        while self.i < len(self.toks) and depth:
                            tk = self.peek()
                            if tk and tk.kind == "punct":
                                if tk.value == "{":
                                    depth += 1
                                elif tk.value == "}":
                                    depth -= 1
                            self.i += 1
            if self.eat_punct(","):
                continue
            if self.eat_punct("}"):
                break
            # 容错：跳过未知 token
            self.i += 1
        return out


class _EnvRef(_Ref):
    def __init__(self, env: dict[str, Any], name: str):
        super().__init__(container=None, key=name, setter=None)
        self._env = env
        self._name = name

    def get(self) -> Any:
        return self._env.get(self._name, UNDEFINED)

    def set(self, value: Any) -> Any:
        self._env[self._name] = value
        return value


class _ChainRef(_Ref):
    """父级尚未定义的成员引用：赋值时自动创建中间容器。"""

    def __init__(self, parent: _Ref, key: Any):
        super().__init__(container=None, key=key, setter=None)
        self._parent = parent
        self._key = key

    def get(self) -> Any:
        parent_val = self._parent.get() if isinstance(self._parent, _Ref) else self._parent
        if isinstance(parent_val, dict):
            return parent_val.get(self._key, UNDEFINED)
        if isinstance(parent_val, list) and isinstance(self._key, int):
            if 0 <= self._key < len(parent_val):
                return parent_val[self._key]
        return UNDEFINED

    def set(self, value: Any) -> Any:
        parent_val = self._parent.get() if isinstance(self._parent, _Ref) else self._parent
        if parent_val is UNDEFINED or parent_val is None:
            parent_val = [] if isinstance(self._key, int) else {}
            if isinstance(self._parent, _Ref):
                self._parent.set(parent_val)
        if isinstance(parent_val, dict):
            parent_val[self._key] = value
        elif isinstance(parent_val, list) and isinstance(self._key, int):
            while len(parent_val) <= self._key:
                parent_val.append(None)
            parent_val[self._key] = value
        return value


def _truthy(v: Any) -> bool:
    if v is UNDEFINED or v is None or v is False:
        return False
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return len(v) > 0
    return True


def _to_num(v: Any) -> float:
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v
    if v is UNDEFINED or v is None:
        return 0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0


def _binary(op: str, a: Any, b: Any) -> Any:
    if a is UNDEFINED:
        a = None
    if b is UNDEFINED:
        b = None
    if op == "+":
        if isinstance(a, str) or isinstance(b, str):
            return _js_str(a) + _js_str(b)
        return _to_num(a) + _to_num(b)
    if op == "-":
        return _to_num(a) - _to_num(b)
    if op == "*":
        return _to_num(a) * _to_num(b)
    if op == "/":
        try:
            return _to_num(a) / _to_num(b)
        except ZeroDivisionError:
            return float("inf")
    if op == "%":
        try:
            return _to_num(a) % _to_num(b)
        except ZeroDivisionError:
            return float("nan")
    if op in ("==", "==="):
        return a == b
    if op in ("!=", "!=="):
        return a != b
    if op == "<":
        return _to_num(a) < _to_num(b) if not (isinstance(a, str) and isinstance(b, str)) else a < b
    if op == ">":
        return _to_num(a) > _to_num(b) if not (isinstance(a, str) and isinstance(b, str)) else a > b
    if op == "<=":
        return _to_num(a) <= _to_num(b)
    if op == ">=":
        return _to_num(a) >= _to_num(b)
    if op == "&&":
        return b if _truthy(a) else a
    if op == "||":
        return a if _truthy(a) else b
    return b


def _js_str(v: Any) -> str:
    if v is None or v is UNDEFINED:
        return "null" if v is None else "undefined"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def eval_js(source: str, env: dict | None = None) -> Any:
    """对 JS 表达式/数据载荷求值。"""
    tokens = _tokenize(source)
    if not tokens:
        return None
    ev = _Evaluator(tokens, env or {})
    out = ev.eval_program()
    if isinstance(out, _Ref):
        out = out.get()
    if out is UNDEFINED:
        return None
    return _clean(out)


def _clean(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, float) and v != v:  # NaN
        return None
    return v


def extract_nuxt_payload(html: str) -> Any:
    """从 HTML 中提取并求值 window.__NUXT__ 载荷；失败返回 None。"""
    if not html:
        return None
    m = re.search(r"window\.__NUXT__\s*=\s*", html)
    if not m:
        return None
    start = m.end()
    end = html.find("</script", start)
    if end < 0:
        end = len(html)
    payload = html[start:end].strip()
    if not payload:
        return None
    try:
        return eval_js(payload)
    except Exception:  # noqa: BLE001
        return None
