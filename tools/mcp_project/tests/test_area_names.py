"""Глобальные имена в функциях задач и wiki, в том числе во вложенных функциях."""
import builtins
from importlib import import_module
from pathlib import Path
import symtable
import unittest

from wikicore.areas import tasks, wiki


def missing_names(table: symtable.SymbolTable, available: set[str]) -> set[str]:
    missing = set()
    if table.get_type() == symtable.SymbolTableType.FUNCTION:
        missing.update(symbol.get_name() for symbol in table.get_symbols()
                       if symbol.is_global() and symbol.is_referenced()
                       and symbol.get_name() not in available)
    for child in table.get_children():
        missing.update(missing_names(child, available))
    return missing


class AreaNames(unittest.TestCase):
    def test_nested_function(self) -> None:
        source = """
def outer(value):
    def inner():
        return len(value) + forgotten
    return inner()
"""
        table = symtable.symtable(source, "<example>", "exec")
        self.assertEqual(missing_names(table, set(vars(builtins))), {"forgotten"})

    def test_modules(self) -> None:
        for package in (tasks, wiki):
            folder = Path(package.__file__).parent
            for path in sorted(folder.glob("*.py")):
                with self.subTest(path=path):
                    module = package if path.stem == "__init__" else import_module(
                        f"{package.__name__}.{path.stem}")
                    table = symtable.symtable(path.read_text("utf-8-sig"), str(path), "exec")
                    available = vars(module).keys() | vars(builtins).keys()
                    self.assertEqual(missing_names(table, available), set())


if __name__ == "__main__":
    unittest.main()
