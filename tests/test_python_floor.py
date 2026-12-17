"""The package runs on its lowest declared Python (``requires-python``, 3.11).

Names added to the standard library later fail only on the old interpreter, and
only on the code path that uses them, so they are rejected here on every Python.
"""

import ast
from pathlib import Path

import seo_suite

PACKAGE = Path(seo_suite.__file__).parent

#: (module, attribute) pairs that need a newer Python than 3.11.
NEWER_THAN_FLOOR = {
    ("typing", "override"): "3.12",
    ("itertools", "batched"): "3.12",
    ("typing", "TypeIs"): "3.13",
    ("typing", "ReadOnly"): "3.13",
    ("warnings", "deprecated"): "3.13",
    ("copy", "replace"): "3.13",
    ("os", "process_cpu_count"): "3.13",
    ("queue", "ShutDown"): "3.13",
    ("uuid", "uuid7"): "3.14",
}
NEWER_MODULES = {"annotationlib": "3.14", "compression": "3.14", "string.templatelib": "3.14"}


def _uses(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            key = (node.value.id, node.attr)
            if key in NEWER_THAN_FLOOR:
                yield node.lineno, f"{key[0]}.{key[1]} needs Python {NEWER_THAN_FLOOR[key]}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                key = (node.module, alias.name)
                if key in NEWER_THAN_FLOOR:
                    yield node.lineno, f"from {key[0]} import {key[1]} needs Python {NEWER_THAN_FLOOR[key]}"
            if node.module in NEWER_MODULES:
                yield node.lineno, f"{node.module} needs Python {NEWER_MODULES[node.module]}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in NEWER_MODULES:
                    yield node.lineno, f"{alias.name} needs Python {NEWER_MODULES[alias.name]}"


def test_package_uses_nothing_newer_than_python_311():
    problems = [
        f"{path.relative_to(PACKAGE.parent)}:{line}: {message}"
        for path in sorted(PACKAGE.rglob("*.py"))
        for line, message in _uses(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert problems == []
