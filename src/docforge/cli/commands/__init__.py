"""Extension point for top-level ``docforge`` commands.

A new command is one module in this package.  Nothing else is edited: the
modules here are discovered when the parser is built.

A command module defines ``register(subparsers)``.  It adds exactly one
top-level sub-command with ``subparsers.add_parser(...)`` and calls
``parser.set_defaults(handler=run)`` on it, where ``run`` takes the parsed
``argparse.Namespace`` and returns the process exit code.  ``main`` calls the
handler inside its usual error handling, so a ``ValueError``,
``RuntimeError``, ``FileNotFoundError`` or ``FileExistsError`` raised by the
handler prints ``error: ...`` and exits 2 like every other command.

Every command module is imported each time the parser is built, including
for unrelated commands.  A module must therefore import only the standard
library at module level and import its feature package (and any optional
dependency) inside the handler.  The handler parses arguments and calls
library functions; logic lives in the feature package.

Modules whose name starts with ``_`` are ignored and can hold shared helpers.
"""

from __future__ import annotations

import argparse
import importlib
import pkgutil


def command_modules() -> tuple[str, ...]:
    """Names of the command modules in this package, sorted."""

    return tuple(sorted(info.name for info in pkgutil.iter_modules(__path__) if not info.name.startswith("_")))


def register_commands(subparsers: argparse._SubParsersAction) -> None:
    """Import every command module and let it add its sub-command.

    Modules are processed in name order.  An import error propagates.  A
    module without ``register``, one that adds no command or more than one,
    one whose command has no callable ``handler`` default, and one that
    reuses an existing command name each raise ``RuntimeError`` naming the
    module.  The name check runs here because Python 3.10's ``argparse``
    silently replaces a sub-command of the same name.
    """

    for name in command_modules():
        module_name = f"{__name__}.{name}"
        module = importlib.import_module(module_name)
        register = getattr(module, "register", None)
        if not callable(register):
            raise RuntimeError(f"CLI command module {module_name} does not define register(subparsers)")
        before = dict(subparsers.choices)
        try:
            register(subparsers)
        except argparse.ArgumentError as exc:
            # Python 3.11+ reports a reused sub-command name this way.
            raise RuntimeError(f"CLI command module {module_name} could not register its command: {exc}") from exc
        after = subparsers.choices
        replaced = sorted(command for command, parser in before.items() if after.get(command) is not parser)
        if replaced:
            raise RuntimeError(
                f"CLI command module {module_name} reuses existing command name(s): {', '.join(replaced)}"
            )
        added = {command: parser for command, parser in after.items() if command not in before}
        parsers = {id(parser): parser for parser in added.values()}
        if len(parsers) != 1:
            found = ", ".join(sorted(added)) or "none"
            raise RuntimeError(f"CLI command module {module_name} must add exactly one command, added: {found}")
        (parser,) = parsers.values()
        if not callable(parser.get_default("handler")):
            raise RuntimeError(
                f"CLI command module {module_name} must call set_defaults(handler=...) on command "
                f"{', '.join(sorted(added))}"
            )


__all__ = ["command_modules", "register_commands"]
