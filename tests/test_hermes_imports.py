"""The plugin imports Hermes internals, most of them only once a call needs them; when Hermes moves one, calls
break while the plugin still loads (Hermes v0.23.6 moved its speech modules: every call hung up on answering)."""
import ast
import sys

import pytest

from conftest import ROOT

# Everything else outside the standard library is Hermes's: a module Hermes renames must not drop out unseen.
THIRD_PARTY = {"numpy", "onnxruntime", "piper", "faster_whisper", "websockets"}


def hermes_imports():
    """Every ``from <Hermes module> import ...`` in the plugin, except fallbacks for older Hermes releases
    (those in an ``except`` block)."""
    for path in sorted(ROOT.glob("*.py")):
        if path.name == "pbx_server.py":  # separate process, never imported by the plugin
            continue
        tree = ast.parse(path.read_text(), str(path))
        fallbacks = {node for handler in ast.walk(tree) if isinstance(handler, ast.ExceptHandler)
                     for node in ast.walk(handler)}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node not in fallbacks:
                top = node.module.split(".")[0]
                if top not in sys.stdlib_module_names and top not in THIRD_PARTY:
                    yield pytest.param(path, node, id=f"{path.name}:{node.lineno}")


@pytest.mark.parametrize("path, statement", list(hermes_imports()))
def test_resolves_in_hermes(path, statement, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))  # importing Hermes writes a profile there
    exec(compile(ast.Module(body=[statement], type_ignores=[]), str(path), "exec"), {})
