"""Blocking opens of existing paths hang on a FIFO. PR #13 hit this twice."""

import ast
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "notedrop"
SAFE_FLAGS = frozenset({"O_NONBLOCK", "O_EXCL", "O_DIRECTORY"})
BLOCKING_PATH_METHODS = frozenset({"read_bytes", "read_text", "write_bytes", "write_text"})
FORBIDDEN_OPEN_FROM_MODULES = frozenset({"os", "io", "codecs", "builtins"})
RAW_FS_PRIMITIVES = frozenset({"open", "unlink", "link", "replace", "rename", "symlink"})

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


def _flags(node, assigned, os_aliases):
    if isinstance(node, ast.Name):
        return set(assigned.get(node.id, ()))
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in os_aliases
        and node.attr.startswith("O_")
    ):
        return {node.attr}
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _flags(node.left, assigned, os_aliases) | _flags(node.right, assigned, os_aliases)
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return set()
    return set()


def _unconditional_flags(func, os_aliases):
    assigned = {}
    for stmt in func.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            assigned[stmt.targets[0].id] = _flags(stmt.value, assigned, os_aliases)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            assigned[stmt.target.id] = _flags(stmt.value, assigned, os_aliases)
        elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
            current = assigned.get(stmt.target.id, set())
            assigned[stmt.target.id] = current | _flags(stmt.value, assigned, os_aliases)
    return assigned


def _collect_imports(tree):
    os_aliases = {"os"}
    aliased_opens = set()
    import_violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module in FORBIDDEN_OPEN_FROM_MODULES
        ):
            for alias in node.names:
                if alias.name == "open":
                    aliased_opens.add(alias.asname or "open")
                    import_violations.append(node.lineno)
    return os_aliases, aliased_opens, import_violations


def _is_packaged_resource_read(call, filename, func_name):
    """Allow only `resources.files(...).joinpath(...).read_bytes()` in `cli.packaged_skill`."""
    if filename != "notedrop/cli.py" or func_name != "packaged_skill":
        return False
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr == "read_bytes"):
        return False
    cur = func.value
    while isinstance(cur, ast.Call) and isinstance(cur.func, ast.Attribute):
        if cur.func.attr == "joinpath":
            cur = cur.func.value
            continue
        if cur.func.attr == "files":
            owner = cur.func.value
            if isinstance(owner, ast.Name) and owner.id == "resources":
                return True
            if (
                isinstance(owner, ast.Attribute)
                and isinstance(owner.value, ast.Name)
                and owner.value.id == "importlib"
                and owner.attr == "resources"
            ):
                return True
        return False
    return False


def _open_kind(call, os_aliases, aliased_opens, filename, func_name):
    func = call.func
    if isinstance(func, ast.Name) and (func.id == "open" or func.id in aliased_opens):
        return "builtin"
    if isinstance(func, ast.Attribute):
        if func.attr == "open":
            if isinstance(func.value, ast.Name) and func.value.id in os_aliases:
                return "os"
            return "builtin"
        if func.attr in BLOCKING_PATH_METHODS:
            if _is_packaged_resource_read(call, filename, func_name):
                return None
            return "builtin"
    return None


def _os_open_flags_arg(call):
    if len(call.args) >= 2:
        return call.args[1]
    for kw in call.keywords:
        if kw.arg == "flags":
            return kw.value
    return None


def _calls(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Call):
        yield node
    for child in ast.iter_child_nodes(node):
        yield from _calls(child)


def _body_violations(body, assigned, filename, os_aliases, aliased_opens, func_name=None):
    violations = []
    for stmt in body:
        for call in _calls(stmt):
            kind = _open_kind(call, os_aliases, aliased_opens, filename, func_name)
            if kind is None:
                continue
            if kind == "builtin":
                violations.append((filename, call.lineno))
                continue
            flags_arg = _os_open_flags_arg(call)
            if flags_arg is None or not (_flags(flags_arg, assigned, os_aliases) & SAFE_FLAGS):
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
    os_aliases, aliased_opens, import_lines = _collect_imports(tree)
    violations = [(filename, lineno) for lineno in import_lines]
    violations.extend(
        _body_violations(
            tree.body,
            _unconditional_flags(tree, os_aliases),
            filename,
            os_aliases,
            aliased_opens,
        )
    )
    functions = [
        node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    for func in functions:
        violations.extend(
            _body_violations(
                func.body,
                _unconditional_flags(func, os_aliases),
                filename,
                os_aliases,
                aliased_opens,
                func_name=func.name,
            )
        )
    return sorted(set(violations))


def raw_fs_primitive_violations(source, filename="<snippet>"):
    """Return raw `os.{open,unlink,link,replace,rename,symlink}` uses outside `notedrop/fs.py`."""
    tree = ast.parse(source)
    os_aliases = {"os"}
    aliased_primitives = {}
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "os":
            for alias in node.names:
                if alias.name in RAW_FS_PRIMITIVES:
                    aliased_primitives[alias.asname or alias.name] = alias.name
                    violations.append((filename, node.lineno, f"os.{alias.name}"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in os_aliases
            and func.attr in RAW_FS_PRIMITIVES
        ):
            violations.append((filename, node.lineno, f"os.{func.attr}"))
        elif isinstance(func, ast.Name) and func.id in aliased_primitives:
            violations.append((filename, node.lineno, f"os.{aliased_primitives[func.id]}"))
    return sorted(set(violations))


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

    def test_path_io_codecs_and_from_imports_are_rejected(self):
        snippet = """
import codecs
import io
from pathlib import Path

def bad(p):
    Path(p).read_bytes()
    Path(p).read_text()
    Path(p).write_bytes(b"x")
    Path(p).write_text("x")
    io.open(p, "rb")
    codecs.open(p, "r")
"""
        self.assertEqual(
            blocking_open_violations(snippet, "notedrop/store.py"),
            [
                ("notedrop/store.py", 7),
                ("notedrop/store.py", 8),
                ("notedrop/store.py", 9),
                ("notedrop/store.py", 10),
                ("notedrop/store.py", 11),
                ("notedrop/store.py", 12),
            ],
        )

    def test_from_os_or_io_open_aliasing_is_rejected(self):
        snippet = """
from os import open as os_open
from io import open as io_open

def bad(p):
    os_open(p, 0)
    io_open(p, "rb")
"""
        self.assertEqual(
            blocking_open_violations(snippet, "notedrop/fs.py"),
            [
                ("notedrop/fs.py", 2),
                ("notedrop/fs.py", 3),
                ("notedrop/fs.py", 6),
                ("notedrop/fs.py", 7),
            ],
        )

    def test_os_open_flags_keyword_arg_checked(self):
        unsafe = """
import os

def bad(p):
    return os.open(p, flags=os.O_RDONLY | os.O_NOFOLLOW)
"""
        safe = """
import os

def ok(p):
    return os.open(p, flags=os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
"""
        self.assertEqual(
            blocking_open_violations(unsafe, "notedrop/fs.py"), [("notedrop/fs.py", 5)]
        )
        self.assertEqual(blocking_open_violations(safe, "notedrop/fs.py"), [])

    def test_packaged_skill_allowlist_is_strictly_scoped(self):
        allowed = """
from importlib import resources

def packaged_skill():
    return resources.files(__package__).joinpath("SKILL.md").read_bytes()
"""
        wrong_file = blocking_open_violations(allowed, "notedrop/store.py")
        right_file = blocking_open_violations(allowed, "notedrop/cli.py")
        path_in_skill = blocking_open_violations(
            """
from pathlib import Path

def packaged_skill():
    return Path("SKILL.md").read_bytes()
""",
            "notedrop/cli.py",
        )
        self.assertEqual(right_file, [])
        self.assertEqual(wrong_file, [("notedrop/store.py", 5)])
        self.assertEqual(path_in_skill, [("notedrop/cli.py", 5)])

    def test_raw_fs_primitives_stay_centralized_in_fs_py(self):
        violations = []
        for path in sorted(PACKAGE.glob("*.py")):
            if path.name == "fs.py":
                continue
            violations.extend(
                raw_fs_primitive_violations(path.read_text(), str(path.relative_to(REPO)))
            )
        self.assertEqual(violations, [])

    def test_raw_fs_primitive_guard_rejects_direct_and_aliased_calls(self):
        snippet = """
import os
import os as _os
from os import replace as swap

def bad(a, b):
    os.open(a, os.O_RDONLY | os.O_NONBLOCK)
    os.unlink(a)
    os.link(a, b)
    os.replace(a, b)
    os.rename(a, b)
    os.symlink(a, b)
    _os.unlink(b)
    swap(a, b)
"""
        self.assertEqual(
            raw_fs_primitive_violations(snippet, "notedrop/store.py"),
            [
                ("notedrop/store.py", 4, "os.replace"),
                ("notedrop/store.py", 7, "os.open"),
                ("notedrop/store.py", 8, "os.unlink"),
                ("notedrop/store.py", 9, "os.link"),
                ("notedrop/store.py", 10, "os.replace"),
                ("notedrop/store.py", 11, "os.rename"),
                ("notedrop/store.py", 12, "os.symlink"),
                ("notedrop/store.py", 13, "os.unlink"),
                ("notedrop/store.py", 14, "os.replace"),
            ],
        )
