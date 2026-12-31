"""The stub that the type checker reads describes the built module."""

import ast
import inspect
from pathlib import Path
import unittest

import agentexpense_core

STUB = Path(__file__).resolve().parents[2] / "tools/typings/agentexpense_core.pyi"


def parameters(function):
    arguments = function.args
    return [a.arg for a in arguments.args + arguments.kwonlyargs]


def described(body):
    """Each function or class of the stub, with its parameters or its members."""
    return {
        node.name: described(node.body)
        if isinstance(node, ast.ClassDef)
        else parameters(node)
        for node in body
        if isinstance(node, ast.ClassDef | ast.FunctionDef)
    }


def built(owner):
    names = {}
    for name, value in vars(owner).items():
        if name.startswith("_") and name != "__new__":
            continue
        if isinstance(value, type):
            names[name] = (
                {}
                if issubclass(value, Exception)
                else built(value) | constructor(value)
            )
        elif callable(value):
            names[name] = list(inspect.signature(value).parameters)
        elif inspect.isgetsetdescriptor(value):
            names[name] = ["self"]
    return names


def constructor(value):
    """PyO3 gives a class's parameters as the signature of the class itself."""
    if "__new__" not in vars(value):
        return {}
    return {"__new__": ["cls", *inspect.signature(value).parameters]}


class TypingsTests(unittest.TestCase):
    maxDiff = None

    def test_the_stub_names_every_function_method_and_parameter(self):
        self.assertEqual(
            described(ast.parse(STUB.read_text()).body), built(agentexpense_core)
        )


if __name__ == "__main__":
    unittest.main()
