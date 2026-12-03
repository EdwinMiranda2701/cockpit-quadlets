#!/usr/bin/python3
# The host-side scripts run on the managed host's Python, which can be 3.6 (python.spawn finds python3 or
# platform-python). Syntax and API guard: `make unit-check`.
#
# ast.parse(feature_version=(3, 6)) is best effort (it accepts f"{x=}" on 3.12), so an AST walk and a
# deny-list catch the rest. When a real python3.6 is on PATH, every file is also compiled with it.

import ast
import glob
import os
import re
import shutil
import subprocess
import sys
import unittest

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src", "lib")
FILES = sorted(glob.glob(os.path.join(LIB, "*.py")))

DENIED_ATTRS = {"removeprefix", "removesuffix", "fromisoformat", "cached_property", "prod", "isascii",
                "to_thread", "bit_count"}
DENIED_MODULES = {"dataclasses", "contextvars", "graphlib", "zoneinfo", "tomllib", "importlib.resources"}
DENIED_KWARGS = {"capture_output", "text"}
# {expr=} self-documenting f-string (3.8); ==, !=, <=, >= are comparisons
FSTRING_EQ = re.compile(r"\{\s*[^{}!:=<>]+?(?<![=!<>])=\s*(![rsa])?\s*(:[^{}]*)?\}")


def problems(path):
    with open(path, encoding="utf-8") as f:
        src = f.read()
    out = []
    try:
        tree = ast.parse(src, path, feature_version=(3, 6))
    except SyntaxError as e:
        return ["%s:%s: not Python 3.6 syntax: %s" % (os.path.basename(path), e.lineno, e.msg)]
    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")
        where = "%s:%s" % (os.path.basename(path), line)
        if isinstance(node, ast.ImportFrom):
            if node.module == "__future__" and any(a.name == "annotations" for a in node.names):
                out.append(where + ": from __future__ import annotations (3.7)")
            if node.module in DENIED_MODULES or any(a.name in DENIED_ATTRS for a in node.names):
                out.append(where + ": imports %s" % node.module)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name in DENIED_MODULES:
                    out.append(where + ": imports %s" % a.name)
        elif isinstance(node, ast.Attribute) and node.attr in DENIED_ATTRS:
            out.append(where + ": .%s is newer than Python 3.6" % node.attr)
        elif isinstance(node, ast.keyword) and node.arg in DENIED_KWARGS:
            out.append(where + ": %s= is newer than Python 3.6 (subprocess)" % node.arg)
        elif isinstance(node, ast.JoinedStr):
            seg = ast.get_source_segment(src, node) or ""
            if FSTRING_EQ.search(seg):
                out.append(where + ": f-string {x=} (3.8)")
        elif isinstance(node, (ast.AsyncFor, ast.AsyncWith, ast.Await)) or \
                (isinstance(node, ast.comprehension) and node.is_async):
            out.append(where + ": async syntax")
        elif isinstance(node, ast.NamedExpr if hasattr(ast, "NamedExpr") else ()):
            out.append(where + ": := (3.8)")
    return out


class Python36(unittest.TestCase):
    def test_files_exist(self):
        self.assertTrue(FILES)

    def test_syntax_and_api(self):
        found = [p for f in FILES for p in problems(f)]
        self.assertEqual(found, [])

    def test_guard_catches_what_feature_version_misses(self):
        # One snippet each: before 3.12, feature_version=(3, 6) already rejects f"{x=}" as a syntax error,
        # and a file that doesn't parse reports only that
        cases = [
            ('x = 1\ny = f"{x=}"\n', True),
            ('z = "a".removeprefix("a")\n', True),
            ('import subprocess\nsubprocess.run(["true"], capture_output=True)\n', True),
            ('x = 1\nw = f"a={x}" if x == 1 else ""\n', False),  # = inside the literal, == outside: fine
        ]
        tmp = os.path.join(os.environ.get("TMPDIR", "/tmp"), "quadlets-compat-%d.py" % os.getpid())
        try:
            for src, flagged in cases:
                with open(tmp, "w") as f:
                    f.write(src)
                found = problems(tmp)
                self.assertEqual(bool(found), flagged, (src, found))
        finally:
            os.unlink(tmp)

    @unittest.skipUnless(shutil.which("python3.6"), "no python3.6 on PATH")
    def test_real_python36_compiles(self):
        for f in FILES:
            subprocess.check_call(["python3.6", "-m", "py_compile", f])


if __name__ == "__main__":
    unittest.main(verbosity=2)
