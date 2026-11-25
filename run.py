"""Launch this directory directly with a 64-bit Python: ``python run.py``."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import re
import runpy
import sys


def load_package():
    """Load the local package without adding its parent directory to sys.path."""
    root = Path(__file__).resolve().parent
    spec = spec_from_file_location(
        "dso_server", root / "__init__.py", submodule_search_locations=[str(root)]
    )
    package = module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)
    return package


def load_env():
    """Load default environment variables from .env if present."""
    import os
    env_file = Path(__file__).resolve().parent / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            value = re.split(r"\s+#", v, maxsplit=1)[0].strip()
            os.environ.setdefault(k.strip(), value)


def log_protocol_identity():
    """Print the selected client command map before opening server sockets."""
    from dso_server.protocol.command_ids import active_table_path, command_id

    table = active_table_path()
    table_name = table.name if table is not None else "built-in"
    commands = (
        ("NewPlayerCommand", "Commands::NewPlayerCommand", 0x001D),
        ("NPCRequestCommand", "Commands::NPCRequestCommand", 0x0029),
        ("MoveCommand", "MoveCommand", 0x005F),
        (
            "CraftingResultAcceptanceCommand",
            "Commands::CraftingResultAcceptanceCommand",
            0x005E,
        ),
    )
    resolved = ", ".join(
        f"{label}=0x{command_id(name, fallback):04x}"
        for label, name, fallback in commands
    )
    print(f"[Protocol] command table={table_name}; {resolved}")


if __name__ == "__main__":
    load_env()
    load_package()
    log_protocol_identity()
    runpy.run_module("dso_server", run_name="__main__")
