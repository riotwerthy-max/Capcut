"""Статическая проверка: все глобальные имена, используемые в функциях, определены (аналог pyflakes F821)."""
import builtins
import pathlib
import symtable
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
errors = []
for path in sorted(ROOT.rglob("*.py")):
    if "tests" in path.parts:
        continue
    src = path.read_text(encoding="utf-8")
    top = symtable.symtable(src, str(path), "exec")
    defined = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported()} | set(dir(builtins))

    def walk(table):
        for sym in table.get_symbols():
            if sym.is_referenced() and (sym.is_global() or (table.get_type() == "module" and not sym.is_assigned()
                                                             and not sym.is_imported())):
                if sym.get_name() not in defined and not (sym.get_name().startswith("__") and sym.get_name().endswith("__")):
                    errors.append(f"{path.relative_to(ROOT)}: {table.get_name()}: неопределённое имя {sym.get_name()}")
        for child in table.get_children():
            walk(child)
    walk(top)
print("\n".join(errors) or "OK: неопределённых имён нет")
sys.exit(1 if errors else 0)
