"""
Static inventory of every tracked Python file. Executes no repository code.

For each file it records, from the AST alone:
  - imports that resolve to nothing (not in the repository, the standard
    library, or the installed environment) -- the file cannot import;
  - module-level statements that do work at import time (calls outside
    `if __name__ == "__main__"`), i.e. importing it has side effects;
  - calls with external effects: process execution, host firewall commands,
    network, privileged commands;
  - whether any other tracked file imports it, and whether a test does.

Usage:  git ls-files -z '*.py' | python assurance/inventory.py > assurance/component_inventory.json

The output is evidence about the source text, not about runtime behavior:
"imports cleanly" here means only that every import names something that
exists, not that the import succeeds.
"""

import ast
import importlib.util
import json
import os
import sys
from collections import defaultdict

EXTERNAL_CALLS = {
    "subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
    "subprocess.check_output", "os.system", "os.popen", "os.execv", "os.execvp",
    "socket.socket", "requests.get", "requests.post", "urllib.request.urlopen",
    "os.remove", "os.rename", "shutil.rmtree", "os.chmod", "os.kill",
}
SENSITIVE_WORDS = ("sudo", "iptables", "ufw", "systemctl", "rm -rf", "shutdown", "reboot")
# Calls at import time that do no meaningful work (path setup, constants).
TRIVIAL_IMPORT_TIME = {
    "sys.path.insert", "sys.path.append", "os.path.dirname", "os.path.join", "os.path.abspath",
    "os.environ.get", "frozenset", "set", "range", "re.compile", "logging.getLogger",
    "dict", "tuple", "list", "TypeVar", "field", "dataclass",
}


def declared_requirements(paths=("requirements.txt", "requirements-dev.txt")):
    """Import names of packages declared in the requirements files."""
    names = set()
    for path in paths:
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8"):
            line = line.split("#")[0].strip()
            if line:
                for sep in "<>=!~[; ":
                    line = line.split(sep)[0]
                names.add(line.lower().replace("-", "_"))
    return names


def module_name(path):
    name = path[:-3].replace("/", ".")
    return name[:-9] if name.endswith(".__init__") else name


def dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def is_main_guard(node):
    return (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__")


def resolvable(name, repo_modules, path, extra_dirs=()):
    top = name.split(".")[0]
    for directory in extra_dirs:
        if os.path.exists(os.path.join(directory, top + ".py")):
            return True
    if name in repo_modules or top in repo_modules or any(m.startswith(name + ".") for m in repo_modules):
        return True
    # modules imported by bare name from the importing file's own directory
    here = os.path.dirname(path)
    if here and (os.path.exists(os.path.join(here, top + ".py")) or os.path.isdir(os.path.join(here, top))):
        return True
    if top in sys.stdlib_module_names:
        return True
    try:
        return importlib.util.find_spec(top) is not None
    except (ImportError, ValueError):
        return False


def analyze(path, repo_modules):
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as error:
        return {"path": path, "parse_error": f"{error.msg} (line {error.lineno})"}

    # Directories the file adds to sys.path with a literal name, e.g.
    # sys.path.insert(0, os.path.join(ROOT, "formal")).
    extra_dirs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and dotted(node.func) in ("sys.path.insert", "sys.path.append"):
            for const in ast.walk(node):
                if isinstance(const, ast.Constant) and isinstance(const.value, str) and const.value:
                    extra_dirs.add(const.value)

    imports, guarded_imports = [], []
    guarded = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for child in ast.walk(node):
                guarded.add(id(child))
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        for name in names:
            (guarded_imports if id(node) in guarded else imports).append(name)

    import_time_calls = []
    for node in tree.body:
        if is_main_guard(node) or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                       ast.ClassDef, ast.Import, ast.ImportFrom)):
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                name = dotted(child.func) or "<call>"
                if name not in TRIVIAL_IMPORT_TIME:
                    import_time_calls.append(f"{name} (line {child.lineno})")
                    break

    external, sensitive = [], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = dotted(node.func)
            if name in EXTERNAL_CALLS:
                shell = any(k.arg == "shell" and isinstance(k.value, ast.Constant) and k.value.value
                            for k in node.keywords)
                external.append(f"{name}{' shell=True' if shell else ''} (line {node.lineno})")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for word in SENSITIVE_WORDS:
                if word in node.value:
                    sensitive.add(word)

    missing = sorted({n for n in imports if not resolvable(n, repo_modules, path, extra_dirs)})
    declared = declared_requirements()
    return {
        "path": path,
        "lines": source.count("\n") + 1,
        # Imports naming nothing in the repo, stdlib, environment or requirements: broken.
        "unresolved_imports": [n for n in missing if n.split(".")[0].lower() not in declared],
        # Declared in requirements.txt but not installed where this ran.
        "declared_dependency_not_installed": [n for n in missing if n.split(".")[0].lower() in declared],
        "optional_imports_missing": sorted({n for n in guarded_imports
                                            if not resolvable(n, repo_modules, path, extra_dirs)}),
        "import_time_calls": import_time_calls,
        "external_effect_calls": external,
        "sensitive_strings": sorted(sensitive),
        "has_main_guard": any(is_main_guard(n) for n in tree.body),
        "_imports": sorted(set(imports + guarded_imports)),
    }


def main():
    paths = sorted(p for p in sys.stdin.read().split("\0") if p.endswith(".py"))
    repo_modules = {module_name(p) for p in paths}
    records = [analyze(p, repo_modules) for p in paths]

    importers = defaultdict(set)
    for record in records:
        for name in record.get("_imports", []):
            for candidate in repo_modules:
                tail = candidate.split(".")[-1]
                if name == candidate or name == tail or name.startswith(candidate + "."):
                    importers[candidate].add(record["path"])
    for record in records:
        mod = module_name(record["path"])
        users = sorted(u for u in importers.get(mod, ()) if u != record["path"])
        record["imported_by"] = users
        record["imported_by_tests"] = any("test" in os.path.basename(u) for u in users)
        record.pop("_imports", None)

    summary = {
        "files": len(records),
        "broken_imports": sorted(r["path"] for r in records if r.get("unresolved_imports")),
        "needs_uninstalled_declared_dependency": sorted(
            r["path"] for r in records if r.get("declared_dependency_not_installed")),
        "import_time_side_effects": sorted(r["path"] for r in records if r.get("import_time_calls")),
        "external_effects": sorted(r["path"] for r in records if r.get("external_effect_calls")),
        "shell_true": sorted(r["path"] for r in records
                             if any("shell=True" in c for c in r.get("external_effect_calls", []))),
        "not_imported_by_anything": sorted(r["path"] for r in records
                                           if not r.get("imported_by") and "test" not in r["path"]),
    }
    json.dump({"generator": "assurance/inventory.py", "summary": summary, "files": records},
              sys.stdout, indent=1, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
