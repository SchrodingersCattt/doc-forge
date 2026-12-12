"""The CLI command extension point: discovery, registration checks and dispatch."""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path

import pytest

import docforge.cli as cli
import docforge.cli.commands as commands


@pytest.fixture
def command_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Add a temporary directory to the command package and return a writer for modules in it."""

    monkeypatch.setattr(commands, "__path__", [*commands.__path__, str(tmp_path)])
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    written: list[str] = []

    def write(name: str, source: str) -> None:
        (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
        importlib.invalidate_caches()
        written.append(f"{commands.__name__}.{name}")

    yield write
    for module_name in written:
        sys.modules.pop(module_name, None)
        attribute = module_name.rsplit(".", 1)[1]
        if hasattr(commands, attribute):
            delattr(commands, attribute)


ECHO = """
from __future__ import annotations


def run(args):
    print(f"echo {args.text}")
    return args.code


def register(subparsers):
    parser = subparsers.add_parser("zz-echo", help="Print a word")
    parser.add_argument("text")
    parser.add_argument("--code", type=int, default=0)
    parser.set_defaults(handler=run)
"""


def temporary_modules() -> tuple[str, ...]:
    """The discovered modules written by a test; real command modules are ignored."""

    return tuple(name for name in commands.command_modules() if name.startswith("zz_"))


def test_discovered_modules_are_sorted_and_built_in_commands_have_no_handler() -> None:
    discovered = commands.command_modules()
    assert list(discovered) == sorted(discovered)
    assert not any(name.startswith("_") for name in discovered)
    assert "handler" not in vars(cli.build_parser().parse_args(["sourcepack", "."]))


def test_a_registered_command_dispatches_and_returns_its_exit_code(command_dir, capsys) -> None:
    command_dir("zz_echo", ECHO)
    assert temporary_modules() == ("zz_echo",)
    assert cli.main(["zz-echo", "hello"]) == 0
    assert capsys.readouterr().out == "echo hello\n"
    assert cli.main(["zz-echo", "again", "--code", "3"]) == 3
    assert capsys.readouterr().out == "echo again\n"


def test_discovery_is_sorted_and_skips_private_modules(command_dir) -> None:
    command_dir("zz_second", ECHO.replace("zz-echo", "zz-second"))
    command_dir("zz_first", ECHO.replace("zz-echo", "zz-first"))
    command_dir("_helpers", "raise RuntimeError('private modules are never imported')\n")
    assert temporary_modules() == ("zz_first", "zz_second")
    choices = cli.build_parser()._subparsers._group_actions[0].choices
    names = list(choices)
    assert names.index("zz-first") < names.index("zz-second")
    assert names.index("slides") < names.index("zz-first")


def test_a_handler_error_uses_the_existing_exit_code_handling(command_dir, capsys) -> None:
    command_dir(
        "zz_fail",
        """
from __future__ import annotations


def run(args):
    if args.kind == "value":
        raise ValueError("selector 'rows[9]' matches nothing")
    if args.kind == "missing":
        raise FileNotFoundError("data/result.json")
    raise KeyError("not an expected error")


def register(subparsers):
    parser = subparsers.add_parser("zz-fail")
    parser.add_argument("kind")
    parser.set_defaults(handler=run)
""",
    )
    assert cli.main(["zz-fail", "value"]) == 2
    captured = capsys.readouterr()
    assert captured.err == "error: selector 'rows[9]' matches nothing\n" and captured.out == ""
    assert cli.main(["zz-fail", "missing"]) == 2
    assert capsys.readouterr().err.startswith("error: ")
    with pytest.raises(KeyError):
        cli.main(["zz-fail", "other"])


def test_nested_sub_commands_dispatch_to_the_innermost_handler(command_dir, capsys) -> None:
    command_dir(
        "zz_group",
        """
from __future__ import annotations


def show(args):
    print(f"show {args.name}")
    return 0


def register(subparsers):
    parser = subparsers.add_parser("zz-group")
    parser.set_defaults(handler=lambda args: parser.error("choose a sub-command"))
    nested = parser.add_subparsers(dest="zz_action")
    leaf = nested.add_parser("show")
    leaf.add_argument("name")
    leaf.set_defaults(handler=show)
""",
    )
    assert cli.main(["zz-group", "show", "curve"]) == 0
    assert capsys.readouterr().out == "show curve\n"
    with pytest.raises(SystemExit) as stopped:
        cli.main(["zz-group"])
    assert stopped.value.code == 2
    assert "choose a sub-command" in capsys.readouterr().err


def test_a_duplicate_of_a_built_in_command_is_refused(command_dir) -> None:
    command_dir(
        "zz_clash",
        """
def register(subparsers):
    parser = subparsers.add_parser("sourcepack")
    parser.set_defaults(handler=lambda args: 0)
""",
    )
    with pytest.raises(RuntimeError) as error:
        cli.build_parser()
    assert "docforge.cli.commands.zz_clash" in str(error.value) and "sourcepack" in str(error.value)
    with pytest.raises(RuntimeError, match="zz_clash"):
        cli.main(["sourcepack", "."])


def test_two_modules_cannot_claim_one_name(command_dir) -> None:
    command_dir("zz_a", ECHO)
    command_dir("zz_b", ECHO)
    with pytest.raises(RuntimeError) as error:
        cli.build_parser()
    assert "docforge.cli.commands.zz_b" in str(error.value) and "zz-echo" in str(error.value)


def test_a_silently_replaced_command_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    # Python 3.10's argparse replaces a sub-command of the same name without an
    # error.  Reproduce that on every version by writing to ``choices`` directly.
    def register(subparsers):
        subparsers.choices["sourcepack"] = argparse.ArgumentParser(prog="replacement")

    module = type(sys)("docforge.cli.commands.zz_replace")
    module.register = register  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(commands, "command_modules", lambda: ("zz_replace",))
    with pytest.raises(RuntimeError, match="zz_replace reuses existing command name\\(s\\): sourcepack"):
        cli.build_parser()


def test_a_module_without_register_is_refused(command_dir) -> None:
    command_dir("zz_empty", "VALUE = 1\n")
    with pytest.raises(RuntimeError, match="docforge.cli.commands.zz_empty does not define register"):
        cli.build_parser()


def test_register_must_add_exactly_one_command_with_a_handler(command_dir) -> None:
    command_dir("zz_none", "def register(subparsers):\n    return None\n")
    with pytest.raises(RuntimeError, match="zz_none must add exactly one command, added: none"):
        cli.build_parser()


def test_register_must_set_a_handler(command_dir) -> None:
    command_dir("zz_nohandler", "def register(subparsers):\n    subparsers.add_parser('zz-nohandler')\n")
    with pytest.raises(RuntimeError, match="zz_nohandler must call set_defaults\\(handler=...\\) on command zz-nohandler"):
        cli.build_parser()


def test_register_cannot_add_two_commands(command_dir) -> None:
    command_dir(
        "zz_two",
        """
def register(subparsers):
    for name in ("zz-one", "zz-two"):
        subparsers.add_parser(name).set_defaults(handler=lambda args: 0)
""",
    )
    with pytest.raises(RuntimeError, match="zz_two must add exactly one command, added: zz-one, zz-two"):
        cli.build_parser()


def test_import_errors_propagate(command_dir) -> None:
    command_dir("zz_broken", "import docforge_module_that_does_not_exist\n")
    with pytest.raises(ModuleNotFoundError, match="docforge_module_that_does_not_exist"):
        cli.build_parser()


def test_built_in_commands_are_unchanged_by_the_hook(capsys) -> None:
    parser = cli.build_parser()
    choices = parser._subparsers._group_actions[0].choices
    for name in ("md2docx", "convert", "pipeline", "slides", "gate", "sourcepack"):
        assert name in choices and choices[name].get_default("handler") is None
    assert cli.main(["sourcepack", "."]) == 2
    assert "provide at least one --allow path" in capsys.readouterr().err
