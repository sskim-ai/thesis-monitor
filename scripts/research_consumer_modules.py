"""Verify the pinned module files actually imported by the Consumer."""

from hashlib import sha256
from importlib import import_module
from pathlib import Path
import subprocess
import sys


REQUIRED = (
    "scripts.research_job_worker",
    "scripts.common_research_execution",
    "scripts.research_execution_request",
    "scripts.research_process_capture",
)


def _check_loaded(root):
    for name, mod in tuple(sys.modules.items()):
        package = name.split(".", 1)[0]
        if mod is None or package not in ("app", "scripts"):
            continue
        origin = getattr(mod, "__file__", None)
        if origin is None or not Path(origin).resolve().is_relative_to(root / package):
            raise ValueError("consumer_module_origin_changed: " + name)
        if hasattr(mod, "__path__"):
            paths = [Path(p).resolve() for p in mod.__path__]
            if paths != [Path(origin).resolve().parent]:
                raise ValueError("consumer_module_search_path_changed: " + name)


def bind(root):
    root = Path(root).resolve(strict=True)
    sys.path.insert(0, str(root))
    import_module("app")
    import_module("scripts")
    _check_loaded(root)


def readback(root, commit):
    root = Path(root).resolve(strict=True)
    modules = {name: import_module(name) for name in REQUIRED}
    _check_loaded(root)
    result = {}
    for name, mod in modules.items():
        relative = name.replace(".", "/") + ".py"
        path = (root / relative).resolve(strict=True)
        if Path(mod.__file__).resolve() != path:
            raise ValueError("consumer_module_origin_changed: " + name)
        expected = subprocess.check_output(
            ["/usr/bin/git", "--no-optional-locks", "-C", str(root), "show", f"{commit}:{relative}"],
            timeout=10,
        )
        actual = path.read_bytes()
        if actual != expected:
            raise ValueError("consumer_module_hash_changed: " + name)
        result[name] = dict(path=str(path), sha256=sha256(actual).hexdigest())
    return result
