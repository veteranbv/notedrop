"""Blocking opens of existing paths hang on a FIFO. PR #13 hit this twice."""

import ast
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "notedrop"
SAFE_FLAGS = frozenset({"O_NONBLOCK", "O_EXCL", "O_DIRECTORY"})

# attach() before 7bd0e17, as described in the PR #13 review: open(src, "rb").
PR13_ATTACH = """
def attach(src):
    with open(src, "rb") as stream:
        return stream.read()
"""

# write_output_file() before bdc4090. --force omitted O_EXCL and there was no O_NONBLOCK,
# so fetch -o FIFO --force blocked in os.open.
PR13_FETCH_FORCE = """
import os

def write_output_file(path, force):
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
    if not force:
        flags |= os.O_EXCL
    return os.open(path, flags, 0o600)
"""


def _flags(node, assigned):
    if isinstance(node, ast.Name):
        return set(assigned.get(node.id, ()))
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
        and node.attr.startswith("O_")
    ):
        return {node.attr}
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _flags(node.left, assigned) | _flags(node.right, assigned)
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return set()
    return set()


def _unconditional_flags(func):
    assigned = {}
    for stmt in func.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            assigned[stmt.targets[0].id] = _flags(stmt.value, assigned)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            assigned[stmt.target.id] = _flags(stmt.value, assigned)
        elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
            current = assigned.get(stmt.target.id, set())
            assigned[stmt.target.id] = current | _flags(stmt.value, assigned)
    return assigned


def _open_kind(call):
    func = call.func
    if isinstance(func, ast.Name) and func.id == "open":
        return "builtin"
    if isinstance(func, ast.Attribute) and func.attr == "open":
        if isinstance(func.value, ast.Name) and func.value.id == "os":
            return "os"
        return "builtin"
    return None


def _calls(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Call):
        yield node
    for child in ast.iter_child_nodes(node):
        yield from _calls(child)


def _body_violations(body, assigned, filename):
    violations = []
    for stmt in body:
        for call in _calls(stmt):
            kind = _open_kind(call)
            if kind is None:
                continue
            if kind == "builtin" or not (
                len(call.args) >= 2 and _flags(call.args[1], assigned) & SAFE_FLAGS
            ):
                violations.append((filename, call.lineno))
    return violations


def blocking_open_violations(source, filename="<snippet>"):
    """Return opens that can block on an existing FIFO.

    An existing path needs os.O_NONBLOCK. os.O_EXCL and os.O_DIRECTORY are safe
    only when they are unconditional: O_EXCL fails if the name exists, and
    O_DIRECTORY fails unless the path is a directory. Use fs.read_regular_file
    for a user-supplied file and fs.write_output_file for a user-supplied output.
    """
    tree = ast.parse(source)
    violations = _body_violations(tree.body, _unconditional_flags(tree), filename)
    functions = [
        node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    for func in functions:
        violations.extend(_body_violations(func.body, _unconditional_flags(func), filename))
    return violations


def _format(violation):
    filename, lineno = violation
    return (
        f"{filename}:{lineno}: open of an existing path must include os.O_NONBLOCK, "
        "or unconditional os.O_EXCL / os.O_DIRECTORY. Use fs.read_regular_file for a "
        "user-supplied file and fs.write_output_file for output. A blocking open hangs "
        "on a FIFO (PR #13 attach and fetch --force)."
    )


class OpenFlagTest(unittest.TestCase):
    def test_package_opens_cannot_block_on_a_fifo(self):
        violations = []
        for path in sorted(PACKAGE.glob("*.py")):
            violations.extend(
                blocking_open_violations(path.read_text(), str(path.relative_to(REPO)))
            )
        self.assertEqual([_format(item) for item in violations], [])

    def test_pr13_attach_and_fetch_force_are_rejected(self):
        attach = blocking_open_violations(PR13_ATTACH, "notedrop/store.py")
        fetch = blocking_open_violations(PR13_FETCH_FORCE, "notedrop/fs.py")
        self.assertEqual(attach, [("notedrop/store.py", 3)])
        self.assertEqual(fetch, [("notedrop/fs.py", 8)])
        message = _format(attach[0])
        self.assertIn("fs.read_regular_file", message)
        self.assertIn("os.O_NONBLOCK", message)
