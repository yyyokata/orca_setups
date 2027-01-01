#!/usr/bin/env python3
"""Pure-stdlib deterministic shell lexer/AST and command analysis.

No file I/O, subprocess execution, or evaluation. Used by _pre_bash_core.py
and lazily by home_shadow_gates.py.
"""
import functools, os, re, shlex

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PY = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")

SHELL_AST_MAX_DEPTH = 8
SHELL_AST_MAX_COUNT = 4000
_LIMIT_HIT_CMDS = set()


def analysis_limit_hit(cmd):
    """True if analyze_commands(cmd) hit the explicit depth/count safety limit."""
    return isinstance(cmd, str) and cmd in _LIMIT_HIT_CMDS


def clear_analysis_limit_hits():
    _LIMIT_HIT_CMDS.clear()

# ---------------------------------------------------------------------------
# Deterministic shell lexer / AST (pure stdlib, no evaluation)
# ---------------------------------------------------------------------------

_OPS = (";;&", ";;", ";&", "&&", "||", "|&", "<<<", "<<-", "<<", "&>>", "&>",
        ">>", ">&", "<&", "<>", ">|", "|", "&", ";", "(", ")", "<", ">", "\n")
_REDIR_OPS = frozenset({"<<<", "<<-", "<<", "&>>", "&>", ">>", ">&", "<&", "<>", ">|", "<", ">"})


def _match_op(text, i):
    for op in _OPS:
        if text.startswith(op, i):
            return op, len(op)
    return text[i], 1


class _Part:
    __slots__ = ("kind", "text", "quoted", "raw", "name", "op", "arg")

    def __init__(self, kind, text="", quoted=False, raw="", name="", op="", arg=""):
        self.kind = kind
        self.text = text
        self.quoted = quoted
        self.raw = raw
        self.name = name
        self.op = op
        self.arg = arg


class Word:
    __slots__ = ("parts", "raw", "start", "end")

    def __init__(self, parts, raw="", start=0, end=0):
        self.parts = parts
        self.raw = raw
        self.start = start
        self.end = end

    def literal(self):
        """Return text iff this is a pure unquoted literal word (reserved-word check)."""
        out = []
        for p in self.parts:
            if p.kind != "lit" or p.quoted:
                return None
            out.append(p.text)
        return "".join(out)

    def assignment(self):
        """Return (name, value_word, append) for shell assignment words, else None.

        Bash only treats an assignment when the NAME and '=' are unquoted; the
        value may be quoted/concatenated/expanded.
        """
        name_chars = []
        for i, p in enumerate(self.parts):
            if p.kind != "lit" or p.quoted:
                return None
            if "=" in p.text:
                before, after = p.text.split("=", 1)
                name_chars.append(before)
                name = "".join(name_chars)
                append = False
                if name.endswith("+"):
                    append = True
                    name = name[:-1]
                if not _IDENT_RE.match(name):
                    return None
                rest = []
                if after:
                    rest.append(_Part("lit", after, False))
                rest.extend(self.parts[i + 1:])
                return name, Word(rest, raw=self.raw, start=self.start, end=self.end), append
            name_chars.append(p.text)
            if not _IDENT_RE.match("".join(name_chars)):
                return None
        return None

    def has_var(self, name):
        for p in self.parts:
            if p.kind == "var" and (p.name == name or name in (p.arg or "")):
                return True
        return False

    def has_unquoted_dynamic(self):
        return any(p.kind in ("var", "cmdsub", "bt", "arith") and not p.quoted for p in self.parts)

    def resolve(self, env, strict=False):
        out = []
        for p in self.parts:
            if p.kind == "lit":
                out.append(p.text)
            elif p.kind == "var":
                val, known = _expand_var(p, env, strict)
                if not known:
                    if strict:
                        return None
                    out.append(p.raw or ("$" + p.name))
                else:
                    out.append(val)
            elif p.kind in ("cmdsub", "bt", "arith", "procsub"):
                if strict:
                    return None
                out.append(p.raw)
        return "".join(out)

    def expand_for_command(self, env):
        res = self.resolve(env, strict=False)
        if self.has_unquoted_dynamic() and res and any(ch in res for ch in " \t\r\n"):
            return res.split()
        return [res]


def _resolve_arg_text(arg, env, strict):
    if not arg:
        return "", True
    if "$" not in arg and "`" not in arg:
        return arg, True
    w, _ = _lex_word(arg, 0, allow_space=True)
    val = w.resolve(env, strict=strict)
    if val is None:
        return "", False
    return val, True


def _expand_var(p, env, strict):
    name, op, arg = p.name, p.op, p.arg
    is_set = name in env
    val = env.get(name, "")
    nonempty = is_set and val != ""
    if op == "":
        if is_set:
            return val, True
        return "", False
    if op in (":-", "-", ":=", "="):
        use_default = (not nonempty) if op.startswith(":") else (not is_set)
        if use_default:
            return _resolve_arg_text(arg, env, strict)
        return val, True
    if op in (":+", "+"):
        use_alt = nonempty if op.startswith(":") else is_set
        if use_alt:
            return _resolve_arg_text(arg, env, strict)
        return "", True
    if op in (":?", "?"):
        if nonempty if op.startswith(":") else is_set:
            return val, True
        return "", False
    if op == "#len":
        if is_set:
            return str(len(val)), True
        return "0", True
    return "", False


def _scan_braces(text, i):
    """Scan ${...}; i is index after '${'. Returns (inner, index_after_close)."""
    n = len(text)
    depth = 1
    j = i
    quote = ""
    while j < n:
        c = text[j]
        if quote:
            if c == "\\" and quote == '"' and j + 1 < n:
                j += 2
                continue
            if c == quote:
                quote = ""
            j += 1
            continue
        if c == "\\" and j + 1 < n:
            j += 2
            continue
        if c in "'\"":
            quote = c
            j += 1
            continue
        if c == "$" and j + 1 < n and text[j + 1] == "{":
            depth += 1
            j += 2
            continue
        if c == "}":
            depth -= 1
            if depth == 0:
                return text[i:j], j + 1
            j += 1
            continue
        j += 1
    return text[i:], n


def _scan_backtick(text, i):
    """Scan `...`; i is index after opening backtick. Returns (inner, index_after_close)."""
    n = len(text)
    j = i
    out = []
    while j < n:
        c = text[j]
        if c == "\\" and j + 1 < n:
            nxt = text[j + 1]
            if nxt in ("$", "`", "\\"):
                out.append(nxt)
            else:
                out.append(c)
                out.append(nxt)
            j += 2
            continue
        if c == "`":
            return "".join(out), j + 1
        out.append(c)
        j += 1
    return "".join(out), n


def _scan_arith(text, i):
    """Scan $((...)); i is index of '$'. Returns (inner, index_after_close) or None."""
    n = len(text)
    if not text.startswith("$((", i):
        return None
    depth = 2
    j = i + 3
    quote = ""
    while j < n:
        c = text[j]
        if quote:
            if c == "\\" and quote == '"' and j + 1 < n:
                j += 2
                continue
            if c == quote:
                quote = ""
            j += 1
            continue
        if c == "\\" and j + 1 < n:
            j += 2
            continue
        if c in "'\"":
            quote = c
            j += 1
            continue
        if c == "(":
            depth += 1
            j += 1
            continue
        if c == ")":
            depth -= 1
            if depth == 0:
                return text[i + 3:j - 1], j + 1
            j += 1
            continue
        j += 1
    return None


def _scan_paren_group(text, i):
    """Scan a parenthesized shell group; i is index after '('. Returns (inner, after_close)."""
    n = len(text)
    depth = 1
    j = i
    quote = ""
    pending = []
    while j < n:
        c = text[j]
        if quote == "'":
            if c == "'":
                quote = ""
            j += 1
            continue
        if quote == '"':
            if c == "\\" and j + 1 < n:
                j += 2
                continue
            if c == '"':
                quote = ""
                j += 1
                continue
            if c == "`":
                _, nj = _scan_backtick(text, j + 1)
                j = nj
                continue
            if c == "$" and j + 1 < n:
                if text.startswith("$((", j):
                    r = _scan_arith(text, j)
                    if r is not None:
                        _, nj = r
                        j = nj
                        continue
                if text[j + 1] == "(":
                    _, nj = _scan_paren_group(text, j + 2)
                    j = nj
                    continue
                if text[j + 1] == "{":
                    _, nj = _scan_braces(text, j + 2)
                    j = nj
                    continue
            j += 1
            continue
        if c == "\\" and j + 1 < n:
            j += 2
            continue
        if c in "'\"":
            quote = c
            j += 1
            continue
        if c == "`":
            _, nj = _scan_backtick(text, j + 1)
            j = nj
            continue
        if c == "$" and j + 1 < n:
            if text.startswith("$((", j):
                r = _scan_arith(text, j)
                if r is not None:
                    _, nj = r
                    j = nj
                    continue
            if text[j + 1] == "(":
                _, nj = _scan_paren_group(text, j + 2)
                j = nj
                continue
            if text[j + 1] == "{":
                _, nj = _scan_braces(text, j + 2)
                j = nj
                continue
        if c == "#" and (j == i or text[j - 1] in " \t\r\n;&|()"):
            while j < n and text[j] != "\n":
                j += 1
            continue
        if c == "<" and j + 1 < n and text[j + 1] == "<" and not text.startswith("<<<", j):
            k = j + 2
            strip_tabs = False
            if k < n and text[k] == "-":
                strip_tabs = True
                k += 1
            while k < n and text[k] in " \t":
                k += 1
            start = k
            qd = ""
            while k < n:
                ch = text[k]
                if qd:
                    if ch == qd:
                        qd = ""
                    k += 1
                    continue
                if ch in "'\"":
                    qd = ch
                    k += 1
                    continue
                if ch == "\\" and k + 1 < n:
                    k += 2
                    continue
                if ch in " \t\r\n;|&()<>":
                    break
                k += 1
            delim = text[start:k].replace("'", "").replace('"', "").replace("\\", "")
            if delim:
                pending.append((delim, strip_tabs))
            j = k
            continue
        if c == "\n":
            j += 1
            if pending:
                for delim, strip_tabs in pending:
                    while j < n:
                        nl = text.find("\n", j)
                        end = nl if nl != -1 else n
                        line = text[j:end]
                        cmp = line.lstrip("\t") if strip_tabs else line
                        j = (nl + 1) if nl != -1 else n
                        if cmp == delim:
                            break
                pending.clear()
            continue
        if c in "<>" and j + 1 < n and text[j + 1] == "(":
            depth += 1
            j += 2
            continue
        if c == "(":
            depth += 1
            j += 1
            continue
        if c == ")":
            depth -= 1
            if depth == 0:
                return text[i:j], j + 1
            j += 1
            continue
        j += 1
    return text[i:], n


def _scan_ansi_c(text, i):
    """Scan $'...'; i is index after opening quote. Returns (decoded, index_after_close)."""
    n = len(text)
    j = i
    out = []
    simple = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b",
              "E": "\x1b", "f": "\f", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
    while j < n:
        c = text[j]
        if c == "'":
            return "".join(out), j + 1
        if c == "\\" and j + 1 < n:
            nxt = text[j + 1]
            if nxt in simple:
                out.append(simple[nxt])
                j += 2
                continue
            if nxt == "x":
                m = re.match(r"[0-9A-Fa-f]{1,2}", text[j + 2:])
                if m:
                    out.append(chr(int(m.group(0), 16)))
                    j += 2 + m.end()
                    continue
            if nxt == "u":
                m = re.match(r"[0-9A-Fa-f]{1,4}", text[j + 2:])
                if m:
                    out.append(chr(int(m.group(0), 16)))
                    j += 2 + m.end()
                    continue
            if nxt in "01234567":
                m = re.match(r"[0-7]{1,3}", text[j + 1:])
                out.append(chr(int(m.group(0), 8)))
                j += 1 + m.end()
                continue
            out.append("\\")
            out.append(nxt)
            j += 2
            continue
        out.append(c)
        j += 1
    return "".join(out), n


def _lex_dollar(text, i, quoted):
    """Lex a $-expansion at text[i]=='$'. Returns (_Part, new_i) or (None, i)."""
    n = len(text)
    if i + 1 >= n:
        return None, i
    c = text[i + 1]
    if c == "(":
        if text.startswith("$((", i):
            r = _scan_arith(text, i)
            if r is not None:
                inner, ni = r
                return _Part("arith", inner, quoted, raw=text[i:ni]), ni
        inner, ni = _scan_paren_group(text, i + 2)
        return _Part("cmdsub", inner, quoted, raw=text[i:ni]), ni
    if c == "{":
        inner, ni = _scan_braces(text, i + 2)
        raw = text[i:ni]
        if not inner:
            return _Part("var", "", quoted, raw=raw, name=""), ni
        if inner.startswith("#") and len(inner) > 1 and _IDENT_RE.match(inner[1:]):
            return _Part("var", inner, quoted, raw=raw, name=inner[1:], op="#len"), ni
        m = re.match(r"([A-Za-z_][A-Za-z0-9_]*|[0-9?@*$!#-])(.*)$", inner, re.S)
        if not m:
            return _Part("var", inner, quoted, raw=raw, name=inner, op="other"), ni
        name, rest = m.groups()
        if not rest:
            return _Part("var", inner, quoted, raw=raw, name=name), ni
        if rest[:2] in (":-", ":=", ":+", ":?"):
            return _Part("var", inner, quoted, raw=raw, name=name, op=rest[:2], arg=rest[2:]), ni
        if rest[0] in "-=+?":
            return _Part("var", inner, quoted, raw=raw, name=name, op=rest[0], arg=rest[1:]), ni
        return _Part("var", inner, quoted, raw=raw, name=name, op="other", arg=rest), ni
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text[i + 1:])
    if m:
        name = m.group(0)
        ni = i + 1 + len(name)
        return _Part("var", name, quoted, raw=text[i:ni], name=name), ni
    if c in "0123456789?@*$!#-":
        return _Part("var", c, quoted, raw=text[i:i + 2], name=c), i + 2
    return None, i


def _lex_dquote(text, i, parts):
    """Lex double-quoted body starting after opening quote. Returns index after closing quote."""
    n = len(text)

    def add_lit(s, q=True):
        if not s:
            return
        if parts and parts[-1].kind == "lit" and parts[-1].quoted == q:
            parts[-1].text += s
        else:
            parts.append(_Part("lit", s, q, raw=s))

    while i < n:
        c = text[i]
        if c == '"':
            return i + 1
        if c == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt in ("$", "`", '"', "\\"):
                add_lit(nxt, True)
            else:
                add_lit("\\" + nxt, True)
            i += 2
            continue
        if c == "$":
            part, ni = _lex_dollar(text, i, True)
            if part is None:
                add_lit("$", True)
                i += 1
            else:
                parts.append(part)
                i = ni
            continue
        if c == "`":
            inner, ni = _scan_backtick(text, i + 1)
            parts.append(_Part("bt", inner, True, raw=text[i:ni]))
            i = ni
            continue
        add_lit(c, True)
        i += 1
    return n


def _lex_word(text, i, allow_space=False):
    """Lex one shell word starting at i. Returns (Word, new_i)."""
    start = i
    n = len(text)
    parts = []

    def add_lit(s, q=False):
        if not s:
            return
        if parts and parts[-1].kind == "lit" and parts[-1].quoted == q:
            parts[-1].text += s
        else:
            parts.append(_Part("lit", s, q, raw=s))

    while i < n:
        c = text[i]
        if not allow_space and c in " \t\r\n":
            break
        if not allow_space and c in "|&;()<>":
            if c in "<>" and i + 1 < n and text[i + 1] == "(":
                inner, ni = _scan_paren_group(text, i + 2)
                parts.append(_Part("procsub", inner, False, raw=text[i:ni], op=c))
                i = ni
                continue
            break
        if allow_space and c in "|&;()<>" and not (c in "<>" and i + 1 < n and text[i + 1] == "("):
            # inside ${...} default text, operators are literal
            add_lit(c, False)
            i += 1
            continue
        if c == "(" and parts and parts[-1].kind == "lit" and not parts[-1].quoted and parts[-1].text.endswith("="):
            inner, ni = _scan_paren_group(text, i + 1)
            add_lit("(" + inner + ")", True)
            i = ni
            continue
        if c == "\\":
            if i + 1 < n:
                if text[i + 1] == "\n":
                    i += 2
                    continue
                add_lit(text[i + 1], True)
                i += 2
                continue
            add_lit("\\", True)
            i += 1
            continue
        if c == "'":
            j = i + 1
            while j < n and text[j] != "'":
                j += 1
            add_lit(text[i + 1:j], True)
            i = j + 1 if j < n else n
            continue
        if c == '"':
            i = _lex_dquote(text, i + 1, parts)
            continue
        if c == "`":
            inner, ni = _scan_backtick(text, i + 1)
            parts.append(_Part("bt", inner, False, raw=text[i:ni]))
            i = ni
            continue
        if c == "$":
            if not allow_space and i + 1 < n and text[i + 1] == "'":
                val, ni = _scan_ansi_c(text, i + 2)
                add_lit(val, True)
                i = ni
                continue
            if not allow_space and i + 1 < n and text[i + 1] == '"':
                i = _lex_dquote(text, i + 2, parts)
                continue
            part, ni = _lex_dollar(text, i, False)
            if part is None:
                add_lit("$", False)
                i += 1
            else:
                parts.append(part)
                i = ni
            continue
        if allow_space and c in " \t\r\n":
            add_lit(c, True)
            i += 1
            continue
        add_lit(c, False)
        i += 1
    return Word(parts, raw=text[start:i], start=start, end=i), i


def _read_heredoc_body(text, i, delim, strip_tabs):
    n = len(text)
    out = []
    j = i
    while j < n:
        nl = text.find("\n", j)
        end = nl if nl != -1 else n
        line = text[j:end]
        cmp = line.lstrip("\t") if strip_tabs else line
        j = (nl + 1) if nl != -1 else n
        if cmp == delim:
            break
        out.append(line + ("\n" if nl != -1 else ""))
    return "".join(out), j


class _Tok:
    __slots__ = ("kind", "value", "pos", "fd", "delim", "quoted_delim", "strip_tabs", "body")

    def __init__(self, kind, value, pos=0, fd=""):
        self.kind = kind
        self.value = value
        self.pos = pos
        self.fd = fd
        self.delim = ""
        self.quoted_delim = False
        self.strip_tabs = False
        self.body = None


def _lex(text):
    toks = []
    i = 0
    n = len(text)
    pending = []
    delim_target = None
    while i < n:
        c = text[i]
        if c in " \t\r":
            i += 1
            continue
        if c == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
            continue
        if c == "\n":
            toks.append(_Tok("op", "\n", i))
            i += 1
            if pending:
                for rt in pending:
                    body, i = _read_heredoc_body(text, i, rt.delim, rt.strip_tabs)
                    rt.body = body
                pending.clear()
            continue
        if c == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c in "<>" and i + 1 < n and text[i + 1] == "(":
            w, i = _lex_word(text, i)
            toks.append(_Tok("word", w, w.start))
            continue
        if c.isdigit():
            j = i
            while j < n and text[j].isdigit():
                j += 1
            if j < n and text[j] in "<>" and not (text[j] in "<>" and j + 1 < n and text[j + 1] == "("):
                op, oplen = _match_op(text, j)
                if op in _REDIR_OPS:
                    tok = _Tok("redir", op, i, fd=text[i:j])
                    toks.append(tok)
                    i = j + oplen
                    if op in ("<<", "<<-"):
                        delim_target = tok
                    continue
        if c in "<>":
            op, oplen = _match_op(text, i)
            if op in _REDIR_OPS:
                tok = _Tok("redir", op, i)
                toks.append(tok)
                i += oplen
                if op in ("<<", "<<-"):
                    delim_target = tok
                continue
        if c in "|&;()":
            op, oplen = _match_op(text, i)
            toks.append(_Tok("op", op, i))
            i += oplen
            continue
        w, i = _lex_word(text, i)
        toks.append(_Tok("word", w, w.start))
        if delim_target is not None:
            delim = w.resolve({}, strict=False)
            delim_target.delim = delim
            delim_target.quoted_delim = any(p.quoted for p in w.parts)
            delim_target.strip_tabs = delim_target.value == "<<-"
            pending.append(delim_target)
            delim_target = None
    if pending:
        for rt in pending:
            if rt.body is None:
                rt.body = ""
    toks.append(_Tok("eof", "", n))
    return toks


class Redirect:
    __slots__ = ("op", "fd", "target", "body", "strip_tabs", "quoted_delim")

    def __init__(self, op, fd="", target=None, body=None, strip_tabs=False, quoted_delim=False):
        self.op = op
        self.fd = fd
        self.target = target
        self.body = body
        self.strip_tabs = strip_tabs
        self.quoted_delim = quoted_delim


class SimpleCommand:
    __slots__ = ("assignments", "words", "redirects")

    def __init__(self, assignments, words, redirects):
        self.assignments = assignments
        self.words = words
        self.redirects = redirects


class Compound:
    __slots__ = ("kind", "scripts", "words", "redirects", "prefix_assigns")

    def __init__(self, kind, scripts, words, redirects, prefix_assigns=None):
        self.kind = kind
        self.scripts = scripts
        self.words = words
        self.redirects = redirects
        self.prefix_assigns = list(prefix_assigns or [])


class Pipeline:
    __slots__ = ("commands", "negated")

    def __init__(self, commands, negated=False):
        self.commands = commands
        self.negated = negated


class AndOr:
    __slots__ = ("pipelines",)

    def __init__(self, pipelines):
        self.pipelines = pipelines


class Script:
    __slots__ = ("items",)

    def __init__(self, items):
        self.items = items


def _wrap_cmd(cmd):
    if cmd is None:
        return None
    return Script([AndOr([("", Pipeline([cmd], False))])])


class _Parser:
    def __init__(self, toks):
        self.toks = toks
        self.i = 0
        self.n = len(toks)

    def cur(self):
        return self.toks[self.i] if self.i < self.n else self.toks[-1]

    def peek(self, k=0):
        j = self.i + k
        return self.toks[j] if j < self.n else self.toks[-1]

    def advance(self):
        t = self.cur()
        if self.i < self.n - 1:
            self.i += 1
        return t

    def is_op(self, *ops):
        t = self.cur()
        return t.kind == "op" and t.value in ops

    def is_word(self, lit=None):
        t = self.cur()
        return t.kind == "word" and (lit is None or t.value.literal() == lit)

    def skip_newlines(self):
        while self.is_op("\n"):
            self.advance()

    def parse_script(self, stop_words=frozenset(), stop_rparen=False, stop_clause=False):
        items = []
        while True:
            while self.is_op("\n", ";", "&"):
                self.advance()
            if self.is_op(";;", ";&", ";;&"):
                if stop_clause:
                    break
                self.advance()
                continue
            if stop_rparen and self.is_op(")"):
                break
            t = self.cur()
            if t.kind == "eof":
                break
            if t.kind == "word" and t.value.literal() in stop_words:
                break
            if self.is_op(")"):
                if stop_rparen:
                    break
                self.advance()
                continue
            if self.is_op("&&", "||", "|", "|&"):
                self.advance()
                continue
            start_i = self.i
            ao = self.parse_and_or(stop_words, stop_rparen, stop_clause)
            if ao is not None and ao.pipelines:
                items.append(ao)
            while self.is_op("\n", ";", "&"):
                self.advance()
            if stop_clause and self.is_op(";;", ";&", ";;&"):
                break
            if stop_rparen and self.is_op(")"):
                break
            if self.i == start_i:
                self.advance()
        return Script(items)

    def parse_and_or(self, stop_words, stop_rparen, stop_clause):
        first = self.parse_pipeline(stop_words, stop_rparen, stop_clause)
        if first is None:
            return None
        pipes = [("", first)]
        while self.is_op("&&", "||"):
            op = self.advance().value
            self.skip_newlines()
            p = self.parse_pipeline(stop_words, stop_rparen, stop_clause)
            if p is None:
                break
            pipes.append((op, p))
        return AndOr(pipes)

    def parse_pipeline(self, stop_words, stop_rparen, stop_clause):
        neg = False
        while True:
            if self.is_word("!"):
                neg = not neg
                self.advance()
                continue
            if self.is_word("time"):
                self.advance()
                if self.is_word("-p") or self.is_word("--"):
                    self.advance()
                continue
            break
        cmd = self.parse_command(stop_words, stop_rparen, stop_clause)
        if cmd is None:
            return None
        cmds = [cmd]
        while self.is_op("|", "|&"):
            self.advance()
            self.skip_newlines()
            c = self.parse_command(stop_words, stop_rparen, stop_clause)
            if c is None:
                break
            cmds.append(c)
        return Pipeline(cmds, neg)

    def parse_redirects(self):
        reds = []
        while self.cur().kind == "redir":
            rt = self.advance()
            target = None
            if self.cur().kind == "word":
                target = self.advance().value
            reds.append(Redirect(rt.value, rt.fd, target, rt.body, rt.strip_tabs, rt.quoted_delim))
        return reds

    def parse_if(self):
        self.advance()
        scripts = []
        scripts.append(self.parse_script(frozenset({"then"})))
        if self.is_word("then"):
            self.advance()
        scripts.append(self.parse_script(frozenset({"elif", "else", "fi"})))
        while self.is_word("elif"):
            self.advance()
            scripts.append(self.parse_script(frozenset({"then"})))
            if self.is_word("then"):
                self.advance()
            scripts.append(self.parse_script(frozenset({"elif", "else", "fi"})))
        if self.is_word("else"):
            self.advance()
            scripts.append(self.parse_script(frozenset({"fi"})))
        if self.is_word("fi"):
            self.advance()
        redirects = self.parse_redirects()
        return Compound("if", scripts, [], redirects)

    def parse_case(self):
        self.advance()
        words = []
        while self.cur().kind != "eof":
            t = self.cur()
            if t.kind == "word":
                if t.value.literal() == "in":
                    self.advance()
                    break
                words.append(t.value)
                self.advance()
                continue
            if t.kind == "redir":
                self.advance()
                if self.cur().kind == "word":
                    words.append(self.advance().value)
                continue
            self.advance()
        scripts = []
        while self.cur().kind != "eof":
            while self.is_op("\n", ";"):
                self.advance()
            if self.is_word("esac"):
                self.advance()
                break
            start_i = self.i
            if self.is_op("("):
                self.advance()
            while self.cur().kind != "eof":
                t = self.cur()
                if t.kind == "op" and t.value == ")":
                    self.advance()
                    break
                if t.kind == "word":
                    words.append(t.value)
                    self.advance()
                    continue
                if t.kind == "redir":
                    self.advance()
                    if self.cur().kind == "word":
                        words.append(self.advance().value)
                    continue
                self.advance()
            body = self.parse_script(frozenset({"esac"}), stop_clause=True)
            scripts.append(body)
            if self.is_op(";;", ";&", ";;&"):
                self.advance()
                continue
            if self.is_word("esac") or self.cur().kind == "eof":
                continue
            if self.i == start_i:
                self.advance()
        redirects = self.parse_redirects()
        return Compound("case", scripts, words, redirects)

    def parse_simple(self, stop_words):
        assignments = []
        words = []
        redirects = []
        while True:
            t = self.cur()
            if t.kind == "eof":
                break
            if t.kind == "redir":
                rt = self.advance()
                target = None
                if self.cur().kind == "word":
                    target = self.advance().value
                redirects.append(Redirect(rt.value, rt.fd, target, rt.body, rt.strip_tabs, rt.quoted_delim))
                continue
            if t.kind == "op":
                break
            if t.kind == "word":
                lit = t.value.literal()
                if not words and not assignments and lit in stop_words:
                    break
                if not words:
                    a = t.value.assignment()
                    if a is not None:
                        assignments.append(a)
                        self.advance()
                        continue
                words.append(t.value)
                self.advance()
                continue
            break
        if not assignments and not words and not redirects:
            return None
        return SimpleCommand(assignments, words, redirects)

    def parse_command(self, stop_words, stop_rparen, stop_clause):
        t = self.cur()
        if t.kind == "op" and t.value == "(":
            nxt = self.peek(1)
            if nxt.kind == "op" and nxt.value == "(" and t.pos + 1 == nxt.pos:
                self.advance()
                self.advance()
                words = []
                depth = 2
                while True:
                    tt = self.cur()
                    if tt.kind == "eof":
                        break
                    if tt.kind == "op" and tt.value == "(":
                        depth += 1
                        self.advance()
                        continue
                    if tt.kind == "op" and tt.value == ")":
                        depth -= 1
                        self.advance()
                        if depth <= 0:
                            break
                        continue
                    if tt.kind == "word":
                        words.append(tt.value)
                    self.advance()
                redirects = self.parse_redirects()
                return Compound("arith", [], words, redirects)
            self.advance()
            script = self.parse_script(frozenset(), stop_rparen=True)
            if self.is_op(")"):
                self.advance()
            redirects = self.parse_redirects()
            return Compound("subshell", [script], [], redirects)
        if t.kind == "word":
            # Shell prefix assignments before a compound command
            # (`VAR=x while ...; do ...; done`) scope to that compound body.
            j = self.i
            prefix_assigns = []
            while j < self.n:
                tt = self.toks[j]
                if tt.kind != "word":
                    break
                a = tt.value.assignment()
                if a is None:
                    break
                prefix_assigns.append(a)
                j += 1
            if prefix_assigns:
                nxt = self.toks[j] if j < self.n else self.toks[-1]
                is_compound = (
                    (nxt.kind == "word" and nxt.value.literal() in (
                        "{", "if", "while", "until", "for", "select", "case",
                        "function", "coproc", "[[",
                    ))
                    or (nxt.kind == "op" and nxt.value == "(")
                )
                if is_compound:
                    for _ in prefix_assigns:
                        self.advance()
                    node = self.parse_command(stop_words, stop_rparen, stop_clause)
                    if isinstance(node, Compound):
                        node.prefix_assigns = list(prefix_assigns)
                    return node
            lit = t.value.literal()
            # function definition: name() compound
            n1, n2 = self.peek(1), self.peek(2)
            if (n1.kind == "op" and n1.value == "(" and n2.kind == "op" and n2.value == ")"):
                name_w = self.advance().value
                self.advance()
                self.advance()
                body = self.parse_command(frozenset(), False, False)
                scripts = [s for s in (_wrap_cmd(body),) if s is not None]
                return Compound("function", scripts, [name_w], self.parse_redirects())
            if lit == "{":
                self.advance()
                script = self.parse_script(frozenset({"}"}))
                if self.is_word("}"):
                    self.advance()
                return Compound("brace", [script], [], self.parse_redirects())
            if lit == "if":
                return self.parse_if()
            if lit in ("while", "until"):
                self.advance()
                cond = self.parse_script(frozenset({"do"}))
                if self.is_word("do"):
                    self.advance()
                body = self.parse_script(frozenset({"done"}))
                if self.is_word("done"):
                    self.advance()
                return Compound("loop", [cond, body], [], self.parse_redirects())
            if lit in ("for", "select"):
                self.advance()
                words = []
                while True:
                    tt = self.cur()
                    if tt.kind == "eof":
                        break
                    if tt.kind == "op" and tt.value in (";", "\n"):
                        self.advance()
                        break
                    if tt.kind == "word":
                        if tt.value.literal() == "do":
                            break
                        words.append(tt.value)
                        self.advance()
                        continue
                    if tt.kind == "redir":
                        self.advance()
                        if self.cur().kind == "word":
                            words.append(self.advance().value)
                        continue
                    self.advance()
                if self.is_word("do"):
                    self.advance()
                body = self.parse_script(frozenset({"done"}))
                if self.is_word("done"):
                    self.advance()
                return Compound("for", [body], words, self.parse_redirects())
            if lit == "case":
                return self.parse_case()
            if lit == "function":
                self.advance()
                words = []
                if self.cur().kind == "word":
                    words.append(self.advance().value)
                if self.is_op("("):
                    self.advance()
                    if self.is_op(")"):
                        self.advance()
                body = self.parse_command(frozenset(), False, False) if self.cur().kind != "eof" else None
                scripts = [s for s in (_wrap_cmd(body),) if s is not None]
                return Compound("function", scripts, words, self.parse_redirects())
            if lit == "[[":
                self.advance()
                words = []
                while True:
                    tt = self.cur()
                    if tt.kind == "eof":
                        break
                    if tt.kind == "word" and tt.value.literal() == "]]":
                        self.advance()
                        break
                    if tt.kind == "word":
                        words.append(tt.value)
                        self.advance()
                        continue
                    if tt.kind == "redir":
                        self.advance()
                        if self.cur().kind == "word":
                            words.append(self.advance().value)
                        continue
                    self.advance()
                return Compound("cond", [], words, self.parse_redirects())
            if lit == "coproc":
                self.advance()
                body = self.parse_command(frozenset(), False, False) if self.cur().kind != "eof" else None
                scripts = [s for s in (_wrap_cmd(body),) if s is not None]
                return Compound("coproc", scripts, [], self.parse_redirects())
        return self.parse_simple(stop_words)


@functools.lru_cache(maxsize=128)
def parse_shell(text):
    try:
        return _Parser(_lex(text)).parse_script()
    except Exception:
        return Script([])


def _scan_text_expansions(text):
    out = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "`":
            inner, i = _scan_backtick(text, i + 1)
            out.append(inner)
            continue
        if c == "$":
            if text.startswith("$((", i):
                r = _scan_arith(text, i)
                if r is not None:
                    inner, ni = r
                    out.extend(_scan_text_expansions(inner))
                    i = ni
                    continue
            if i + 1 < n and text[i + 1] == "(":
                inner, ni = _scan_paren_group(text, i + 2)
                out.append(inner)
                i = ni
                continue
            if i + 1 < n and text[i + 1] == "{":
                inner, ni = _scan_braces(text, i + 2)
                out.extend(_scan_text_expansions(inner))
                i = ni
                continue
            i += 1
            continue
        i += 1
    return out


def _is_assignment_token(tok):
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", tok, re.S)
    return (m.group(1), m.group(2)) if m else None


def _split_env_s(s):
    try:
        return shlex.split(s)
    except Exception:
        return s.split()


def unwrap_argv(argv):
    """Strip wrapper commands (env/command/exec/timeout/nohup/...).

    Returns (head_or_None, args, env_assigns) where env_assigns is a list of
    (name, value), ("-u", name), or ("__clear__", "") entries applied in order.
    """
    args = list(argv)
    env_assigns = []
    while True:
        if not args:
            return None, [], env_assigns
        head = args[0]
        rest = args[1:]
        base = os.path.basename(head.rstrip("/")) if head else ""
        if base == "env":
            j = 0
            end_opts = False
            found = False
            while j < len(rest):
                t = rest[j]
                if not end_opts and t == "--":
                    end_opts = True
                    j += 1
                    continue
                if not end_opts and t in ("-i", "--ignore-environment"):
                    env_assigns.append(("__clear__", ""))
                    j += 1
                    continue
                if not end_opts and t in ("-0", "--null", "-v", "--debug"):
                    j += 1
                    continue
                if not end_opts and t in ("-u", "--unset"):
                    if j + 1 < len(rest):
                        env_assigns.append(("-u", rest[j + 1]))
                    j += 2
                    continue
                if not end_opts and t.startswith("--unset="):
                    env_assigns.append(("-u", t.split("=", 1)[1]))
                    j += 1
                    continue
                if not end_opts and t.startswith("-u") and len(t) > 2:
                    env_assigns.append(("-u", t[2:]))
                    j += 1
                    continue
                if not end_opts and t in ("-C", "--chdir"):
                    j += 2
                    continue
                if not end_opts and t.startswith("--chdir="):
                    j += 1
                    continue
                if not end_opts and (t == "-S" or (t.startswith("-S") and len(t) > 2)):
                    if t == "-S":
                        if j + 1 < len(rest):
                            sval = rest[j + 1]
                            rest = rest[:j] + _split_env_s(sval) + rest[j + 2:]
                        else:
                            j += 1
                    else:
                        sval = t[2:]
                        rest = rest[:j] + _split_env_s(sval) + rest[j + 1:]
                    continue
                if not end_opts and t.startswith("-") and t != "-":
                    j += 1
                    continue
                a = _is_assignment_token(t)
                if a is not None:
                    env_assigns.append(a)
                    j += 1
                    continue
                args = rest[j:]
                found = True
                break
            if not found:
                return None, [], env_assigns
            continue
        if base == "command":
            j = 0
            noexec = False
            while j < len(rest) and rest[j].startswith("-") and rest[j] != "-":
                t = rest[j]
                if t == "--":
                    j += 1
                    break
                if t in ("-v", "-V") or (not t.startswith("--") and any(ch in t[1:] for ch in "vV")):
                    noexec = True
                j += 1
            if noexec:
                return None, [], env_assigns
            args = rest[j:]
            continue
        if base == "exec":
            j = 0
            while j < len(rest) and rest[j].startswith("-") and rest[j] != "-":
                t = rest[j]
                if t == "--":
                    j += 1
                    break
                if t == "-a" and j + 1 < len(rest):
                    j += 2
                    continue
                j += 1
            args = rest[j:]
            continue
        if base in ("nohup", "setsid"):
            j = 0
            while j < len(rest) and rest[j].startswith("-") and rest[j] != "-":
                if rest[j] == "--":
                    j += 1
                    break
                j += 1
            args = rest[j:]
            continue
        if base == "timeout":
            j = 0
            while j < len(rest) and rest[j].startswith("-") and rest[j] != "-":
                t = rest[j]
                if t == "--":
                    j += 1
                    break
                if t in ("-s", "--signal", "-k", "--kill-after") and j + 1 < len(rest):
                    j += 2
                    continue
                j += 1
            if j < len(rest):
                j += 1
            args = rest[j:]
            continue
        if base == "nice":
            j = 0
            while j < len(rest) and rest[j].startswith("-") and rest[j] != "-":
                t = rest[j]
                if t == "--":
                    j += 1
                    break
                if t == "-n" and j + 1 < len(rest):
                    j += 2
                    continue
                j += 1
            args = rest[j:]
            continue
        if base == "stdbuf":
            j = 0
            while j < len(rest) and rest[j].startswith("-") and rest[j] != "-":
                t = rest[j]
                if t == "--":
                    j += 1
                    break
                if t in ("-i", "-o", "-e") and j + 1 < len(rest):
                    j += 2
                    continue
                j += 1
            args = rest[j:]
            continue
        if base == "ionice":
            j = 0
            while j < len(rest) and rest[j].startswith("-") and rest[j] != "-":
                t = rest[j]
                if t == "--":
                    j += 1
                    break
                if t in ("-c", "-n", "-p", "-P", "-u") and j + 1 < len(rest):
                    j += 2
                    continue
                j += 1
            args = rest[j:]
            continue
        if base == "sudo":
            j = 0
            end_opts = False
            while j < len(rest):
                t = rest[j]
                if not end_opts and t == "--":
                    end_opts = True
                    j += 1
                    continue
                if not end_opts and t.startswith("-") and t != "-":
                    if t in ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "-R") and j + 1 < len(rest):
                        j += 2
                        continue
                    j += 1
                    continue
                a = _is_assignment_token(t)
                if a is not None:
                    env_assigns.append(a)
                    j += 1
                    continue
                break
            args = rest[j:]
            continue
        return head, rest, env_assigns


def _apply_env_assigns(base_env, assigns):
    """Apply ordered env-wrapper entries (set / unset / clear) to a copy."""
    out = dict(base_env)
    for item in assigns or ():
        name = item[0]
        if name == "__clear__":
            out = {}
        elif name == "-u":
            out.pop(item[1], None)
        else:
            out[name] = item[1]
    return out


class ExecCommand:
    __slots__ = ("argv", "assignments", "redirects", "env", "child_env", "local_vars", "depth", "raw_words", "in_expansion", "override")

    def __init__(self, argv, assignments, redirects, env, child_env, local_vars, depth, raw_words, in_expansion=False, override=False):
        self.argv = argv
        self.assignments = assignments
        self.redirects = redirects
        self.env = env
        self.child_env = child_env
        self.local_vars = local_vars
        self.depth = depth
        self.raw_words = raw_words
        self.in_expansion = in_expansion
        self.override = override


def _shell_invocation_mode(args):
    """Return (mode, script_index) for bash/sh style argv; mode in c|stdin|file."""
    j = 0
    saw_c = False
    saw_s = False
    while j < len(args):
        t = args[j]
        if t == "--":
            j += 1
            break
        if t.startswith("-") and t != "-":
            if t.startswith("--"):
                j += 1
                continue
            if "c" in t[1:]:
                saw_c = True
            if "s" in t[1:]:
                saw_s = True
            if "o" in t[1:] and j + 1 < len(args):
                j += 2
                continue
            j += 1
            continue
        if t.startswith("+") and t != "+":
            j += 1
            continue
        break
    if saw_c:
        return "c", (j if j < len(args) else None)
    if saw_s or j >= len(args):
        return "stdin", None
    return "file", j


def _decode_backslash_text(s):
    out = []
    i = 0
    n = len(s)
    simple = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "\\": "\\", "0": "\x00"}
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt == "x":
                m = re.match(r"[0-9A-Fa-f]{1,2}", s[i + 2:])
                if m:
                    out.append(chr(int(m.group(0), 16)))
                    i += 2 + m.end()
                    continue
            out.append(nxt)
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _printf_literal_text(args):
    if not args:
        return ""
    fmt = args[0]
    rest = args[1:]
    if "%" in fmt and rest:
        pieces = re.split(r"(%[sb])", fmt)
        out = []
        ai = 0
        for pc in pieces:
            if pc in ("%s", "%b"):
                if ai < len(rest):
                    out.append(_decode_backslash_text(rest[ai]) if pc == "%b" else rest[ai])
                    ai += 1
            else:
                out.append(_decode_backslash_text(pc))
        while ai < len(rest):
            out.append(" " + rest[ai])
            ai += 1
        return "".join(out)
    return _decode_backslash_text(fmt)


def analyze_commands(cmd, base_env=None):
    """Parse cmd and return all executable simple commands (recursively)."""
    out = []
    if not isinstance(cmd, str) or not cmd:
        return out
    script = parse_shell(cmd)
    base = dict(os.environ if base_env is None else base_env)
    state = {"count": 0, "limit_hit": False}

    def mark_limit():
        state["limit_hit"] = True

    def scan_word(word, env, local_vars, export_env, depth, in_expansion):
        for p in word.parts:
            if p.kind in ("cmdsub", "bt", "procsub"):
                nested = parse_shell(p.text)
                if nested is not None:
                    walk(nested, dict(env), dict(local_vars), dict(export_env), depth + 1, True)
            elif p.kind == "arith":
                for inner in _scan_text_expansions(p.text):
                    nested = parse_shell(inner)
                    if nested is not None:
                        walk(nested, dict(env), dict(local_vars), dict(export_env), depth + 1, True)
            elif p.kind == "var" and "$" in (p.arg or ""):
                for inner in _scan_text_expansions(p.arg):
                    nested = parse_shell(inner)
                    if nested is not None:
                        walk(nested, dict(env), dict(local_vars), dict(export_env), depth + 1, True)

    def scan_redirect(r, env, local_vars, export_env, depth, in_expansion):
        if r.target is not None:
            scan_word(r.target, env, local_vars, export_env, depth, in_expansion)
        if r.op in ("<<", "<<-") and r.body and not r.quoted_delim:
            for inner in _scan_text_expansions(r.body):
                nested = parse_shell(inner)
                if nested is not None:
                    walk(nested, dict(env), dict(local_vars), dict(export_env), depth + 1, True)

    def run_nested_script(script_text, env, local_vars, export_env, depth, in_expansion):
        if not script_text:
            return
        if depth > SHELL_AST_MAX_DEPTH:
            mark_limit()
            return
        nested = parse_shell(script_text)
        if nested is not None:
            walk(nested, env, local_vars, export_env, depth + 1, in_expansion)

    def literal_producer_text(node, env):
        if not isinstance(node, SimpleCommand) or not node.words:
            return ""
        argv0 = [w.resolve(env, strict=False) for w in node.words]
        head, args, _ = unwrap_argv(argv0)
        if head is None:
            return ""
        hb = os.path.basename(head.rstrip("/"))
        if hb == "echo":
            parts = []
            interpret = False
            for a in args:
                if a in ("-n", "-e", "-E", "-ne", "-en", "-nE", "-En"):
                    if "e" in a:
                        interpret = True
                    continue
                parts.append(_decode_backslash_text(a) if interpret else a)
            return "\n".join(parts)
        if hb == "printf":
            return _printf_literal_text(args)
        if hb == "cat":
            for r in node.redirects:
                if r.op in ("<<", "<<-") and r.body:
                    return r.body
                if r.op == "<<<" and r.target is not None:
                    return r.target.resolve(env, strict=False)
        return ""

    def process_simple(node, shell_env, local_vars, export_env, depth, in_expansion):
        state["count"] += 1
        if state["count"] > SHELL_AST_MAX_COUNT:
            mark_limit()
            return
        cmd_env = dict(shell_env)
        prefix_list = []
        for name, vw, append in node.assignments:
            val = vw.resolve(cmd_env, strict=True)
            if val is None:
                vb = vw.resolve(cmd_env, strict=False)
                prefix_list.append((name, None, append, vb))
            else:
                if append:
                    val = cmd_env.get(name, "") + val
                cmd_env[name] = val
                prefix_list.append((name, val, append, val))
        for name, vw, append in node.assignments:
            scan_word(vw, cmd_env, local_vars, export_env, depth, in_expansion)
        for w in node.words:
            scan_word(w, cmd_env, local_vars, export_env, depth, in_expansion)
        for r in node.redirects:
            scan_redirect(r, cmd_env, local_vars, export_env, depth, in_expansion)
        argv = []
        raw_words = []
        for idx, w in enumerate(node.words):
            parts = w.expand_for_command(cmd_env) if idx == 0 else [w.resolve(cmd_env, strict=False)]
            for p in parts:
                argv.append(p)
                raw_words.append(w)
        local_snapshot = dict(local_vars)
        for name, val, append, vb in prefix_list:
            if val is not None:
                local_snapshot[name] = val
        child_env = dict(export_env)
        for name, val, append, vb in prefix_list:
            if val is not None:
                child_env[name] = val
        head, args, w_assigns = unwrap_argv(argv)
        eff_env = _apply_env_assigns(child_env, w_assigns)
        override = bool(node.words) and eff_env.get("ORCA_OWNER_OVERRIDE") == "1"
        out.append(ExecCommand(argv, prefix_list, node.redirects, cmd_env, child_env, local_snapshot, depth, raw_words, in_expansion, override))
        if not node.words:
            for name, val, append, vb in prefix_list:
                if val is not None:
                    shell_env[name] = val
                    local_vars[name] = val
            return
        head0 = argv[0] if argv else ""
        base0 = os.path.basename(head0.rstrip("/")) if head0 else ""
        if base0 in ("export", "declare", "typeset") and len(argv) >= 2:
            is_export = base0 == "export" or any(
                a.startswith("-") and not a.startswith("--") and "x" in a[1:] for a in argv[1:])
            for tok in argv[1:]:
                if tok.startswith("-") or tok == "--":
                    continue
                a = _is_assignment_token(tok)
                if a is not None:
                    name, val = a
                    shell_env[name] = val
                    local_vars[name] = val
                    if is_export:
                        export_env[name] = val
                elif is_export and _IDENT_RE.match(tok):
                    if tok in shell_env:
                        export_env[tok] = shell_env[tok]
                    else:
                        export_env.setdefault(tok, "")
        elif base0 == "unset":
            for tok in argv[1:]:
                if tok.startswith("-"):
                    continue
                shell_env.pop(tok, None)
                local_vars.pop(tok, None)
                export_env.pop(tok, None)
        nested_child = _apply_env_assigns(child_env, w_assigns)
        nested_local = _apply_env_assigns(local_snapshot, w_assigns)
        if head is None:
            return
        hbase = os.path.basename(head.rstrip("/"))
        if hbase in ("bash", "sh", "zsh", "dash", "ksh"):
            mode, sidx = _shell_invocation_mode(args)
            if mode == "c" and sidx is not None:
                run_nested_script(args[sidx], nested_child, nested_local, nested_child, depth, in_expansion)
            elif mode == "stdin":
                for r in node.redirects:
                    if r.op in ("<<", "<<-") and r.body:
                        run_nested_script(r.body, nested_child, nested_local, nested_child, depth, in_expansion)
                    elif r.op == "<<<" and r.target is not None:
                        sval = r.target.resolve(cmd_env, strict=False)
                        if sval:
                            run_nested_script(sval, nested_child, nested_local, nested_child, depth, in_expansion)
        elif hbase == "eval":
            script_text = " ".join(args)
            if script_text.strip():
                run_nested_script(script_text, dict(cmd_env), dict(nested_local), dict(nested_child), depth, in_expansion)

    def walk(script, shell_env, local_vars, export_env, depth, in_expansion):
        if depth > SHELL_AST_MAX_DEPTH or state["count"] > SHELL_AST_MAX_COUNT:
            mark_limit()
            return
        for item in script.items:
            for op, pipeline in item.pipelines:
                for node in pipeline.commands:
                    if isinstance(node, SimpleCommand):
                        process_simple(node, shell_env, local_vars, export_env, depth, in_expansion)
                    elif isinstance(node, Compound):
                        comp_shell = shell_env
                        comp_local = local_vars
                        comp_export = export_env
                        if node.prefix_assigns:
                            comp_shell = dict(shell_env)
                            comp_local = dict(local_vars)
                            comp_export = dict(export_env)
                            for name, vw, append in node.prefix_assigns:
                                val = vw.resolve(comp_shell, strict=True)
                                if val is None:
                                    val = vw.resolve(comp_shell, strict=False)
                                if append:
                                    val = comp_shell.get(name, "") + val
                                comp_shell[name] = val
                                comp_local[name] = val
                                comp_export[name] = val
                                scan_word(vw, comp_shell, comp_local, comp_export, depth, in_expansion)
                        for w in node.words:
                            scan_word(w, comp_shell, comp_local, comp_export, depth, in_expansion)
                        for r in node.redirects:
                            scan_redirect(r, comp_shell, comp_local, comp_export, depth, in_expansion)
                        if node.kind == "subshell":
                            sub_env = dict(comp_shell)
                            sub_local = dict(comp_local)
                            sub_export = dict(comp_export)
                            for s in node.scripts:
                                walk(s, sub_env, sub_local, sub_export, depth + 1, in_expansion)
                        elif node.kind == "function":
                            for s in node.scripts:
                                walk(s, dict(comp_shell), dict(comp_local), dict(comp_export), depth + 1, in_expansion)
                        else:
                            for s in node.scripts:
                                walk(s, comp_shell, comp_local, comp_export, depth + 1, in_expansion)
                if len(pipeline.commands) > 1:
                    for idx, node in enumerate(pipeline.commands):
                        if not isinstance(node, SimpleCommand) or not node.words:
                            continue
                        argv0 = [w.resolve(shell_env, strict=False) for w in node.words]
                        head, args, _ = unwrap_argv(argv0)
                        if head is None:
                            continue
                        hb = os.path.basename(head.rstrip("/"))
                        if hb not in ("bash", "sh", "zsh", "dash", "ksh"):
                            continue
                        mode, _ = _shell_invocation_mode(args)
                        if mode != "stdin":
                            continue
                        for prev in pipeline.commands[:idx]:
                            text = literal_producer_text(prev, shell_env)
                            if text:
                                run_nested_script(text, dict(shell_env), dict(local_vars), dict(export_env), depth, True)

    try:
        walk(script, base, {}, dict(base), 0, False)
    except Exception:
        if state["limit_hit"]:
            _LIMIT_HIT_CMDS.add(cmd)
        return out
    if state["limit_hit"]:
        _LIMIT_HIT_CMDS.add(cmd)
    return out


_TRIVIAL_OVERRIDE_HEADS = frozenset({
    # Only pure shell/env declarations and transparent shell wrappers are
    # non-substantive. Every real command (including cat/head/tail/sleep/grep/
    # ls/echo/printf/env/read) is substantive and must carry its own override.
    "bash", "sh", "zsh", "dash", "ksh", "eval",
    "export", "unset", "declare", "typeset", "local", "readonly",
    "set", "shift", "return", "exit", "true", "false", ":",
})


def _is_pure_output_producer(ec, hb, args):
    """Unoverridden pure text/stdin producers feeding another command.

    They cannot read/write files through arguments, so requiring an override
    on them would break `echo "$(ORCA_OWNER_OVERRIDE=1 cmd)"` and
    `echo '...' | bash` / `cat <<EOF | sh`; real gated commands (cat with file
    args, head/tail/sleep/grep/ls, ...) remain substantive.
    """
    if ec.override:
        return False
    if hb in ("echo", "printf"):
        return not ec.redirects
    if hb == "cat":
        if any(not a.startswith("-") for a in args):
            return False
        ops = {r.op for r in ec.redirects}
        return bool(ec.redirects) and ops <= {"<<", "<<-", "<<<"}
    return False


def _override_substantive(ec):
    """True if ec is a real command (not a transparent shell wrapper or no-op)."""
    if not ec.argv:
        return False
    head, args, _ = unwrap_argv(ec.argv)
    if head is None:
        return False
    hb = os.path.basename(head.rstrip("/"))
    if hb in ("bash", "sh", "zsh", "dash", "ksh", "eval"):
        return False
    if hb in _TRIVIAL_OVERRIDE_HEADS:
        return False
    if _is_pure_output_producer(ec, hb, args):
        return False
    return True


def owner_override_cmd(cmd, env=None):
    """True iff every substantive executed command carries ORCA_OWNER_OVERRIDE=1.

    Scoped prefix assignments (for example `ORCA_OWNER_OVERRIDE=1 true; cmd`)
    and expansion-only overrides must not authorize an unrelated later command.
    Per-invocation override for orca gates is exposed separately by
    orca_invocations_detailed().
    """
    base = os.environ if env is None else env
    if base.get("ORCA_OWNER_OVERRIDE") == "1":
        return True
    if not isinstance(cmd, str) or not cmd:
        return False
    try:
        substantive = [ec for ec in analyze_commands(cmd, base_env=env) if _override_substantive(ec)]
        if not substantive:
            return False
        return all(ec.override for ec in substantive)
    except Exception:
        return False


_ORCA_GLOBAL_VALUE_OPTS = ("--environment", "--pairing-code")
_ORCA_GLOBAL_BOOL_OPTS = ("--json", "-j", "--debug", "-d", "--full")
_ORCA_HELP_OPTS = ("--help", "-h")


def _parse_orca_argv(args):
    """Skip known orca global options and return (group, sub, rest).

    Value options (--environment/--pairing-code and = forms) are skipped both
    before the group and between group and sub so their values are never
    mistaken for subcommands. Boolean globals are skipped. --help/-h is
    preserved in rest for downstream help handling.
    """
    rest = []
    j = 0
    n = len(args)

    def _skip_globals(idx):
        while idx < n:
            t = args[idx]
            if t in _ORCA_HELP_OPTS:
                rest.append(t)
                idx += 1
                continue
            if t in _ORCA_GLOBAL_VALUE_OPTS:
                idx += 2
                continue
            if any(t.startswith(opt + "=") for opt in _ORCA_GLOBAL_VALUE_OPTS):
                idx += 1
                continue
            if t in _ORCA_GLOBAL_BOOL_OPTS:
                idx += 1
                continue
            break
        return idx

    j = _skip_globals(j)
    if j >= n:
        return "", "", rest
    group = args[j]
    j += 1
    j = _skip_globals(j)
    if j >= n:
        return group, "", rest
    sub = args[j]
    j += 1
    if j < n:
        rest.extend(args[j:])
    return group, sub, rest


def orca_invocations_detailed(cmd):
    """Return [(group, sub, args, override)] for actual orca invocations."""
    out = []
    if not isinstance(cmd, str) or not cmd:
        return out
    try:
        for ec in analyze_commands(cmd):
            if not ec.argv:
                continue
            head, args, w_assigns = unwrap_argv(ec.argv)
            if head is None:
                continue
            base = os.path.basename(head.rstrip("/")).lower()
            hw = ec.raw_words[0] if ec.raw_words else None
            is_orca = base == "orca" or (hw is not None and hw.has_var("ORCA_CLI_COMMAND"))
            if not is_orca:
                continue
            group, sub, rest = _parse_orca_argv(args)
            out.append((group, sub, rest, ec.override))
    except Exception:
        return out
    return out


def orca_invocations(cmd):
    """Return [(group, sub, args)] for actual orca invocations in cmd."""
    return [(g, s, a) for g, s, a, _ov in orca_invocations_detailed(cmd)]


def _python_script_arg(args):
    i = 0
    while i < len(args):
        t = args[i]
        if t in ("-W", "-X"):
            i += 2
            continue
        if t in ("-m", "-c"):
            return None
        if t.startswith("-") and t != "-":
            i += 1
            continue
        return t
    return None


def _is_jump_head(head, args):
    if not head:
        return False
    base = os.path.basename(head.rstrip("/"))
    if base == "jump_session.py":
        return True
    if _PY.match(base):
        script = _python_script_arg(args)
        if script and os.path.basename(script.rstrip("/")) == "jump_session.py":
            return True
    return False


def _args_session_value(args):
    val = None
    i = 0
    while i < len(args):
        t = args[i]
        if t == "--session":
            if i + 1 < len(args):
                val = args[i + 1]
                i += 2
                continue
            i += 1
            continue
        if t.startswith("--session="):
            val = t.split("=", 1)[1]
        i += 1
    return val


def _args_mlurelay_host_session(args):
    return _args_session_value(args) == "mlurelay_host"


def mlurelay_host_hit(cmd):
    """True iff cmd actually targets the mlurelay_host jump session.

    SESSION=mlurelay_host only counts when the executed command is a real
    jump_session.py invocation and the variable is in its effective env.
    """
    if not isinstance(cmd, str) or not cmd:
        return False
    try:
        for ec in analyze_commands(cmd):
            if not ec.argv:
                continue
            head, args, w_assigns = unwrap_argv(ec.argv)
            if head is None:
                continue
            if not _is_jump_head(head, args):
                continue
            arg_session = _args_session_value(args)
            if arg_session is not None:
                if arg_session == "mlurelay_host":
                    return True
                continue
            eff = _apply_env_assigns(ec.child_env, w_assigns)
            if eff.get("SESSION") == "mlurelay_host":
                return True
    except Exception:
        return False
    return False
