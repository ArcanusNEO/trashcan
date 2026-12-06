#!/usr/bin/env python3
"""Minify a C source or header file without touching a single token.

Everything the C grammar treats as optional goes away:

* comments (``/* ... */`` and ``// ...``),
* indentation, blank lines and every line break that is not needed to
  terminate a preprocessor directive, including the ``\\`` continuations
  of multi-line macros,
* spaces between tokens, except where dropping one would glue the two
  tokens into a different token (``int x`` -> ``intx``, ``a + +b`` ->
  ``a ++b``, ``x / *p`` -> ``x /*p``).

Identifiers, literals, punctuators and their order are emitted verbatim,
so ``clang-format`` re-flows the result into the layout of the input
(comments and blank lines excepted).

Whitespace is not optional in one place, and it is handled:
``#define NAME (`` keeps its space, otherwise the object-like macro would
silently become a function-like one.

The one token whose *value* changes is ``__LINE__``: line numbers are
different after minification.  Everything else is character-for-character
the same program.

Usage::

    minify_c.py INPUT [-o OUTPUT] [--keep-license] [--check] [--quiet]

Without ``-o`` the result goes to stdout.  ``--check`` (needs ``-o``)
verifies that input and output have the same preprocessing tokens
(clang), preprocess to the same text (gcc) and that clang-format
restores the input's tokens, when those tools are available.  The last
part needs a clang-format configuration that keeps the token order
(``SortIncludes: Never``).
"""

import argparse
import difflib
import os
import re
import shutil
import string
import subprocess
import sys
import tempfile

DIGITS = frozenset("0123456789")
IDENT_START = frozenset(string.ascii_letters + "_$")
IDENT_CONT = IDENT_START | DIGITS
LITERAL_PREFIXES = frozenset(("L", "u", "U", "u8"))
PUNCTUATORS = sorted(
    ("%:%:", "<<=", ">>=", "...", "->", "++", "--", "<<", ">>", "<=", ">=",
     "==", "!=", "&&", "||", "*=", "/=", "%=", "+=", "-=", "&=", "^=", "|=",
     "##", "<:", ":>", "<%", "%>", "%:",
     "[", "]", "(", ")", "{", "}", ".", "&", "*", "+", "-", "~", "!", "/",
     "%", "<", ">", "^", "|", "?", ":", ";", "=", ",", "#"),
    key=len, reverse=True)
DIRECTIVES_WITH_HEADER = frozenset(("include", "include_next", "import"))
DIRECTIVES_WITH_MESSAGE = frozenset(("error", "warning", "assert", "ident",
                                      "sccs"))


class LexError(Exception):
    """The input is not lexically valid C, or uses something unsupported."""


class Token:
    __slots__ = ("kind", "text", "sol", "ws", "line")

    def __init__(self, kind, text, sol, ws, line):
        self.kind = kind    # ident | number | string | char | punct | hdr
        self.text = text
        self.sol = sol      # first token on its logical line
        self.ws = ws        # preceded by whitespace or a comment
        self.line = line    # physical line in the input


def is_ident_start(c):
    # bytes >= 0x80 are accepted like gcc's extended identifiers do
    return c in IDENT_START or c >= "\x80"


def is_ident_cont(c):
    return c in IDENT_CONT or c >= "\x80"


def lex_string(src, i):
    """Lex a string or character literal starting at the quote ``src[i]``.

    A backslash-new-line inside the literal is a splice (translation
    phase 2) and is dropped together with the newline; the value of the
    literal does not change.
    """
    quote = src[i]
    n = len(src)
    j = i + 1
    while j < n:
        c = src[j]
        if c == "\\":
            j += 3 if src.startswith("\\\r\n", j) else 2
        elif c == quote:
            text = src[i:j + 1]
            return text.replace("\\\r\n", "").replace("\\\n", ""), j + 1
        elif c == "\n":
            break
        else:
            j += 1
    raise LexError("unterminated %s literal on line %d"
                   % ("string" if quote == '"' else "character",
                      src.count("\n", 0, i) + 1))


def lex_token(src, i, header=False):
    """Lex one preprocessing token at ``src[i]``; returns (kind, text, end)."""
    n = len(src)
    c = src[i]
    if header and c == "<":
        j = src.find(">", i + 1)
        if j < 0 or "\n" in src[i:j] or "\r" in src[i:j]:
            raise LexError("unterminated header-name")
        return "hdr", src[i:j + 1], j + 1
    if is_ident_start(c):
        j = i + 1
        while j < n and is_ident_cont(src[j]):
            j += 1
        name = src[i:j]
        if name in LITERAL_PREFIXES and j < n and src[j] in "\"'":
            lit, k = lex_string(src, j)
            return "string", name + lit, k
        return "ident", name, j
    if c in DIGITS or (c == "." and src[i + 1:i + 2] in DIGITS):
        # pp-number: keeps going through identifier chars, '.' and the sign
        # after an exponent / base-2 exponent marker
        j = i + 1
        while j < n:
            ch = src[j]
            if ch in "eEpP" and src[j + 1:j + 2] in ("+", "-"):
                j += 2
            elif is_ident_cont(ch) or ch == ".":
                j += 1
            else:
                break
        return "number", src[i:j], j
    if c in "\"'":
        lit, k = lex_string(src, i)
        return ("string" if c == '"' else "char"), lit, k
    for p in PUNCTUATORS:
        if src.startswith(p, i):
            return "punct", p, i + len(p)
    raise LexError("unexpected character %r on line %d"
                   % (c, src.count("\n", 0, i) + 1))


def lex(src):
    """Split *src* into preprocessing tokens.

    Returns ``(tokens, info)``.  Whitespace and comments are skipped but
    leave a trace in Token.sol / Token.ws.  ``info`` holds the number of
    comment bytes dropped and the text of a leading block comment (the
    licence notice), if any.
    """
    n = len(src)
    tokens = []
    comment_bytes = 0
    license_text = None
    seen_token = False
    i = 0
    line = 1
    sol = True
    ws = False
    in_directive = False
    depth = 0            # token index within the current directive
    want_header = False  # the next token may be a <header-name>
    while i < n:
        c = src[i]
        if c == "\n":
            line += 1
            i += 1
            sol, ws = True, True
            in_directive = want_header = False
            continue
        if c == "\r":
            if src.startswith("\r\n", i):
                line += 1
                i += 2
                sol, ws = True, True
                in_directive = want_header = False
            else:
                i += 1
                ws = True
            continue
        if c in " \t\f\v":
            i += 1
            ws = True
            continue
        if c == "\\":
            # backslash-new-line splice: whitespace, but not a line break
            # as far as directives are concerned
            if src.startswith("\\\r\n", i):
                i += 3
            elif src.startswith("\\\n", i):
                i += 2
            else:
                raise LexError("stray '\\' on line %d" % line)
            line += 1
            ws = True
            continue
        if c == "/" and src.startswith("/*", i):
            end = src.find("*/", i + 2)
            if end < 0:
                raise LexError("unterminated comment on line %d" % line)
            if not seen_token and license_text is None:
                license_text = src[i:end + 2]
            comment_bytes += end + 2 - i
            line += src.count("\n", i, end + 2)
            i = end + 2
            ws = True
            continue
        if c == "/" and src.startswith("//", i):
            start = i
            i += 2
            while i < n and src[i] != "\n":
                if src[i] == "\\" and (src.startswith("\\\n", i)
                                       or src.startswith("\\\r\n", i)):
                    # phase 2 splices the next line into the comment
                    line += 1
                    i += 3 if src[i + 1:i + 2] == "\r" else 2
                    continue
                i += 1
            comment_bytes += i - start
            ws = True
            continue
        kind, text, j = lex_token(src, i, want_header)
        want_header = False
        tokens.append(Token(kind, text, sol, ws, line))
        seen_token = True
        if sol:
            in_directive = text == "#"
            depth = 0
        else:
            depth += 1
        if in_directive and depth == 1 and text in DIRECTIVES_WITH_HEADER:
            want_header = True
        sol, ws = False, False
        i = j
    return tokens, {"comment_bytes": comment_bytes, "license": license_text}


def lex_simple(src):
    """Lex a run of text in expression context (no directives, no comments)."""
    toks = []
    i = 0
    n = len(src)
    while i < n:
        c = src[i]
        if c in " \t\f\v\r\n":
            i += 1
            continue
        if c == "\\" and (src.startswith("\\\n", i)
                          or src.startswith("\\\r\n", i)):
            i += 2
            continue
        if c == "/" and src[i + 1:i + 2] in ("*", "/"):
            raise LexError("comment")
        kind, text, i = lex_token(src, i)
        toks.append((kind, text))
    return toks


def need_space(prev, nxt):
    """True when ``prev`` and ``nxt`` cannot be written back to back.

    Decided by re-lexing the concatenation: unless it comes back as
    exactly the same two tokens, a space is required.
    """
    try:
        toks = lex_simple(prev + nxt)
    except LexError:
        return True
    return len(toks) != 2 or toks[0][1] != prev or toks[1][1] != nxt


def newline(out):
    if out and not out[-1].endswith("\n"):
        out.append("\n")


def render_directive(line):
    """Render one directive (``line[0]`` is the ``#``) without its newlines."""
    if len(line) == 1:
        return "#"
    parts = ["#"]
    prev = "#"
    name = line[1].text
    if need_space(prev, name):
        parts.append(" ")
    parts.append(name)
    prev = name
    body = line[2:]
    if name in DIRECTIVES_WITH_MESSAGE:
        # the rest of the line is a diagnostic message: keep its words apart
        parts.extend(" " + t.text for t in body)
        return "".join(parts)
    force_space = name in DIRECTIVES_WITH_HEADER and bool(body)
    if name == "define" and body:
        macro, body = body[0], body[1:]
        if need_space(prev, macro.text):
            parts.append(" ")
        parts.append(macro.text)
        prev = macro.text
        # the standard wants white-space between the macro name and the
        # replacement list; only a '(' glued to the name (function-like
        # macro) may follow without one
        force_space = not (body and body[0].text == "(" and not body[0].ws)
    for t in body:
        if force_space or t.kind == "hdr" or need_space(prev, t.text):
            parts.append(" ")
        parts.append(t.text)
        prev = t.text
        force_space = False
    return "".join(parts)


def render(tokens):
    """Re-emit tokens with the minimum of separators.

    Directives are the only things that keep a line of their own; the
    tokens of a directive ending and the next logical line starting are
    separated by exactly one newline.
    """
    out = []
    prev = None
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.text == "#":
            if not tok.sol:
                raise LexError("stray '#' on line %d" % tok.line)
            j = i + 1
            while j < n and not tokens[j].sol:
                j += 1
            newline(out)
            out.append(render_directive(tokens[i:j]))
            out.append("\n")
            prev = None
            i = j
            continue
        if prev is not None and need_space(prev, tok.text):
            out.append(" ")
        out.append(tok.text)
        prev = tok.text
        i += 1
    text = "".join(out)
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def minify(src, keep_license=False):
    tokens, info = lex(src)
    text = render(tokens)
    if keep_license and info["license"]:
        text = info["license"] + "\n" + text
    return text, info


# ---------------------------------------------------------------------------
# --check helpers

# kind 'text'[flags]Loc=<...>; text and flags (e.g. [UnClean='...']) may
# span lines
RAW_TOKEN_RE = re.compile(r"^(\w+) '(.*?)'((?:\s+\[[^\]]*\])*)\s+Loc=<",
                          re.M | re.S)


def clang_raw_tokens(clang, path):
    """Non-whitespace raw tokens of *path* as (kind, text, start-of-line)."""
    cmd = [clang, "-fsyntax-only", "-x", "c", "-Xclang", "-dump-raw-tokens",
           path]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)
    dump = proc.stdout if "Loc=<" in proc.stdout else proc.stderr
    toks = []
    for m in RAW_TOKEN_RE.finditer(dump):
        kind, text, flags = m.groups()
        if kind.lower() in ("unknown", "comment"):
            continue
        toks.append((kind, text, "[StartOfLine]" in flags if kind == "hash"
                     else False))
    return toks or None


def gcc_pp_tokens(gcc, path):
    """Tokens of ``gcc -E -P -dD`` output: the fully preprocessed text.

    ``__LINE__`` is replaced by ``0`` on the way in: its value is the one
    thing minification is allowed to change, and it ends up expanded in
    the preprocessed text.
    """
    with open(path, "rb") as f:
        src = f.read().decode("utf-8", "surrogateescape")
    src = re.sub(r"\b__LINE__\b", "0", src)
    cmd = [gcc, "-E", "-P", "-dD", "-x", "c",
           "-I" + os.path.dirname(os.path.abspath(path)), "-"]
    proc = subprocess.run(cmd, input=src.encode("utf-8", "surrogateescape"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", "surrogateescape"))
        return None
    text = proc.stdout.decode("utf-8", "surrogateescape")
    try:
        return lex_simple(text)
    except LexError as e:
        sys.stderr.write("gcc output of %s could not be tokenised: %s\n"
                         % (path, e))
        return None


def first_difference(a, b):
    for k, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return k
    return None if len(a) == len(b) else min(len(a), len(b))


def code_of(lines):
    """Token texts of every line that carries code (comments and blank
    lines contribute nothing)."""
    out = []
    for line in lines:
        try:
            toks = [t.text for t in lex(line)[0]]
        except LexError:    # line inside a block comment
            continue
        if toks:
            out.append(toks)
    return out


def same_code(c_lines, b_lines):
    """True when two line groups carry the same tokens (comments and
    blank lines ignored)."""
    return code_of(c_lines) == code_of(b_lines)


def format_report(fmt, original, minified):
    """Describe how clang-format(minified) differs from the input.

    The pass/fail criterion is that the restored file has exactly the
    tokens of the input; the line counts are for humans.
    """
    with tempfile.TemporaryDirectory() as tmp:
        restored = os.path.join(tmp, "restored.h")
        formatted = os.path.join(tmp, "formatted.h")
        for src, dst in ((minified, restored), (original, formatted)):
            with open(dst, "wb") as f:
                subprocess.run([fmt, "--style=file", src], stdout=f,
                               check=True)
        with open(original, "rb") as f:
            a_text = f.read().decode("utf-8", "surrogateescape")
        with open(formatted, "rb") as f:
            c_text = f.read().decode("utf-8", "surrogateescape")
        with open(restored, "rb") as f:
            b_text = f.read().decode("utf-8", "surrogateescape")
    a, c, b = a_text.splitlines(), c_text.splitlines(), b_text.splitlines()

    ta = [t.text for t in lex(a_text)[0]]
    tb = [t.text for t in lex(b_text)[0]]
    k = first_difference(ta, tb)
    tokens_ok = k is None

    code_lines = set(tok.line for tok in lex(c_text)[0])
    removed, inserted, changed = [], [], []
    matcher = difflib.SequenceMatcher(None, c, b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "delete":
            removed += range(i1 + 1, i2 + 1)
        elif tag == "insert":
            inserted += b[j1:j2]
        elif tag == "replace":
            changed.append((c[i1:i2], b[j1:j2]))
    comment_like = sum(1 for n in removed if n not in code_lines)
    comment_only = sum(1 for p in changed if same_code(*p))
    print("clang-format round trip: input is %sclang-format-clean; "
          "tokens(restored) == tokens(input): %s"
          % ("" if a == c else "NOT ",
             "yes" if tokens_ok else "NO (token %d)" % k))
    print("  lines vs clang-format(input): %d missing "
          "(comment/blank lines: %d), %d inserted, %d changed "
          "(comment-only: %d)"
          % (len(removed), comment_like, len(inserted), len(changed),
             comment_only))
    for c_lines, b_lines in [p for p in changed if not same_code(*p)][:3]:
        print("  - %s\n  + %s" % (" | ".join(c_lines)[:120],
                                  " | ".join(b_lines)[:120]))
    return tokens_ok


def report(name, a, b, ok):
    """Print the outcome of one token-stream comparison."""
    k = None if a is None or b is None else first_difference(a, b)
    if a is None or b is None:
        return ok
    if k is None:
        print("%s: identical (%d tokens)" % (name, len(a)))
    else:
        print("%s: DIFFER at token %d: %r vs %r" % (name, k, a[k:k + 3],
                                                     b[k:k + 3]))
        ok = False
    return ok


def check(original, minified):
    ok = True
    clang = shutil.which("clang")
    if clang:
        a = clang_raw_tokens(clang, original)
        b = clang_raw_tokens(clang, minified)
        if a is None or b is None:
            ok = False
            print("clang raw tokens: could not parse the dump")
        else:
            ok = report("clang raw tokens", a, b, ok)
    else:
        print("clang raw tokens: clang not found, skipped")
    gcc = shutil.which("gcc")
    if gcc:
        a = gcc_pp_tokens(gcc, original)
        b = gcc_pp_tokens(gcc, minified)
        if a is None:
            print("gcc -E -dD: the input does not preprocess, skipped")
        elif b is None:
            ok = False
            print("gcc -E -dD: the OUTPUT does not preprocess")
        else:
            ok = report("gcc -E -dD", a, b, ok)
    else:
        print("gcc -E -dD: gcc not found, skipped")
    fmt = shutil.which("clang-format")
    if fmt and not format_report(fmt, original, minified):
        ok = False
    return ok


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Minify a C source or header file without touching "
                    "a single token.")
    ap.add_argument("input")
    ap.add_argument("-o", "--output", help="write here instead of stdout")
    ap.add_argument("--keep-license", action="store_true",
                    help="keep a leading block comment (the licence notice)")
    ap.add_argument("--check", action="store_true",
                    help="verify that the output has the same tokens as "
                         "the input (needs -o)")
    ap.add_argument("--quiet", action="store_true",
                    help="do not print the size summary")
    args = ap.parse_args(argv)
    if args.check and not args.output:
        ap.error("--check needs -o")

    with open(args.input, "rb") as f:
        data = f.read()
    src = data.decode("utf-8", "surrogateescape")
    try:
        text, info = minify(src, args.keep_license)
    except LexError as e:
        sys.exit("%s: %s" % (args.input, e))
    out = text.encode("utf-8", "surrogateescape")

    if args.output:
        if os.path.abspath(args.output) == os.path.abspath(args.input):
            sys.exit("refusing to overwrite the input")
        with open(args.output, "wb") as f:
            f.write(out)
    else:
        sys.stdout.buffer.write(out)
    if not args.quiet:
        sys.stderr.write("%s: %d -> %d bytes (%.1f%% kept), "
                         "%d comment bytes dropped\n"
                         % (args.input, len(data), len(out),
                            100.0 * len(out) / max(len(data), 1),
                            info["comment_bytes"]))
    if args.check and not check(args.input, args.output):
        sys.exit(1)


if __name__ == "__main__":
    main()
