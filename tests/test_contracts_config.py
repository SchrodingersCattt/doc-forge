"""Layered configuration: precedence, key and type checks, manifest rendering."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional, TypeVar

import pytest

from docforge.contracts import CONFIG_LAYERS, ConfigLayer, ResolvedConfig, digest_json, is_digest, resolve_config


# The schemas live at module level and use string annotations (see the
# ``__future__`` import above), which is how backends will declare them.
@dataclass(frozen=True)
class RenderConfig:
    columns: str = "one"
    figure_span: Literal["column", "page"] = "column"
    font_size: float = 10.0
    dpi: int = 300
    line_numbers: bool = False
    template: Path | None = None
    stylesheet: Optional[Path] = None
    formats: tuple[str, ...] = ("svg",)
    size: tuple[float, float] | None = None
    title: str | None = None
    extra: dict[str, int] = field(default_factory=dict)
    note: Any = None

    def __post_init__(self) -> None:
        if self.columns not in {"one", "two"}:
            raise ValueError(f"columns must be 'one' or 'two': {self.columns!r}")
        if self.line_numbers and self.template is None:
            raise ValueError("line_numbers requires a template")


@dataclass(frozen=True)
class RequiredConfig:
    target: str
    retries: int = 0


@dataclass
class MutableConfig:
    value: int = 0


@dataclass(frozen=True)
class UnresolvableConfig:
    value: MissingType = None  # type: ignore[name-defined]  # noqa: F821


Unbound = TypeVar("Unbound")


@dataclass(frozen=True)
class OddConfig:
    tags: frozenset[str] = frozenset()
    generic: Unbound = None  # type: ignore[assignment]


def test_other_annotations_are_instance_checked_or_refused() -> None:
    resolved = resolve_config(OddConfig, [ConfigLayer("project", {"tags": frozenset({"b", "a"})})])
    assert resolved.value.tags == frozenset({"a", "b"})
    assert resolved.to_manifest()["values"]["tags"] == ["a", "b"]
    with pytest.raises(ValueError, match="config key 'tags' in layer 'project': expected frozenset\\[str\\], got list"):
        resolve_config(OddConfig, [ConfigLayer("project", {"tags": ["a"]})])
    with pytest.raises(TypeError, match="config key 'generic' of OddConfig: unsupported config annotation"):
        resolve_config(OddConfig, [ConfigLayer("project", {"generic": 1})])


def test_layer_order_is_fixed() -> None:
    assert CONFIG_LAYERS == ("backend-default", "project", "target", "override")


def test_defaults_come_from_the_schema() -> None:
    resolved = resolve_config(RenderConfig, [])
    assert isinstance(resolved, ResolvedConfig)
    assert resolved.value == RenderConfig()
    assert set(resolved.origins) == {item for item in RenderConfig.__dataclass_fields__}
    assert set(resolved.origins.values()) == {"backend-default"}


def test_higher_layers_win_and_origins_are_recorded() -> None:
    resolved = resolve_config(
        RenderConfig,
        [
            ConfigLayer("backend-default", {"dpi": 150, "columns": "two"}),
            ConfigLayer("project", {"dpi": 200, "font_size": 9.5, "figure_span": "page"}, source="project profile"),
            ConfigLayer("target", {"dpi": 600, "title": "Supplement"}),
            ConfigLayer("override", {"font_size": 11.0}),
        ],
    )
    assert resolved.value == RenderConfig(
        columns="two", figure_span="page", font_size=11.0, dpi=600, title="Supplement",
    )
    assert resolved.origins["columns"] == "backend-default"
    assert resolved.origins["figure_span"] == "project"
    assert resolved.origins["dpi"] == "target"
    assert resolved.origins["title"] == "target"
    assert resolved.origins["font_size"] == "override"
    assert resolved.origins["formats"] == "backend-default"


def test_any_subset_of_layers_may_be_given() -> None:
    resolved = resolve_config(RenderConfig, [ConfigLayer("project", {"dpi": 200}), ConfigLayer("override", {"dpi": 72})])
    assert resolved.value.dpi == 72 and resolved.origins["dpi"] == "override"


def test_layers_out_of_order_or_duplicated_are_rejected() -> None:
    with pytest.raises(ValueError, match="'project' must come before 'target'"):
        resolve_config(RenderConfig, [ConfigLayer("target", {}), ConfigLayer("project", {})])
    with pytest.raises(ValueError, match="'backend-default' must come before 'override'"):
        resolve_config(RenderConfig, [ConfigLayer("override", {}), ConfigLayer("backend-default", {})])
    with pytest.raises(ValueError, match="'target' is given more than once"):
        resolve_config(RenderConfig, [ConfigLayer("target", {"dpi": 1}), ConfigLayer("target", {"dpi": 2})])
    with pytest.raises(ValueError, match="unknown config layer: 'user'"):
        ConfigLayer("user", {})
    with pytest.raises(TypeError, match="expects ConfigLayer items"):
        resolve_config(RenderConfig, [{"dpi": 1}])  # type: ignore[list-item]


def test_unknown_keys_name_the_key_and_the_layer() -> None:
    with pytest.raises(ValueError) as error:
        resolve_config(RenderConfig, [ConfigLayer("project", {"dpi": 200}), ConfigLayer("target", {"colour": "red"}, source="target main")])
    message = str(error.value)
    assert "'colour'" in message and "'target'" in message and "target main" in message and "RenderConfig" in message
    with pytest.raises(ValueError, match="non-string key"):
        ConfigLayer("project", {1: "x"})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="values must be a mapping"):
        ConfigLayer("project", [("dpi", 1)])  # type: ignore[arg-type]


def test_permitted_overrides_limit_only_the_override_layer() -> None:
    layers = [ConfigLayer("project", {"columns": "two", "dpi": 200}), ConfigLayer("override", {"dpi": 72})]
    assert resolve_config(RenderConfig, layers, permitted_overrides={"dpi", "title"}).value.dpi == 72
    assert resolve_config(RenderConfig, layers, permitted_overrides=None).value.dpi == 72
    with pytest.raises(ValueError) as error:
        resolve_config(RenderConfig, layers, permitted_overrides=("title",))
    assert "'dpi'" in str(error.value) and "'override'" in str(error.value)
    with pytest.raises(ValueError, match="'dpi' may not be set"):
        resolve_config(RenderConfig, layers, permitted_overrides=())
    with pytest.raises(ValueError, match="permitted override\\(s\\) colour are not keys of config schema RenderConfig"):
        resolve_config(RenderConfig, layers, permitted_overrides={"dpi", "colour"})


def test_schema_validation_runs_on_the_merged_values() -> None:
    with pytest.raises(ValueError, match="columns must be 'one' or 'two': 'three'"):
        resolve_config(RenderConfig, [ConfigLayer("project", {"columns": "three"})])
    # A conditional requirement is judged on the final values, not per layer.
    with pytest.raises(ValueError, match="line_numbers requires a template"):
        resolve_config(RenderConfig, [ConfigLayer("project", {"line_numbers": True})])
    resolved = resolve_config(
        RenderConfig, [ConfigLayer("project", {"line_numbers": True}), ConfigLayer("target", {"template": "templates/base.docx"})]
    )
    assert resolved.value.line_numbers is True and resolved.value.template == Path("templates/base.docx")


def test_optional_annotations_resolve_under_future_annotations() -> None:
    # The annotations are strings here; ``X | None`` and ``Optional[X]`` must both work.
    assert isinstance(RenderConfig.__dataclass_fields__["template"].type, str)
    resolved = resolve_config(
        RenderConfig,
        [
            ConfigLayer("project", {"template": "templates/base.docx", "stylesheet": "styles/site.css", "title": "Main"}),
            ConfigLayer("target", {"title": None, "stylesheet": None, "size": [8.5, 6]}),
        ],
    )
    assert resolved.value.template == Path("templates/base.docx")
    assert resolved.value.stylesheet is None and resolved.origins["stylesheet"] == "target"
    assert resolved.value.title is None and resolved.origins["title"] == "target"
    assert resolved.value.size == (8.5, 6.0)


def test_only_unambiguous_coercions_are_applied() -> None:
    resolved = resolve_config(
        RenderConfig,
        [ConfigLayer("project", {"template": "templates/base.docx", "formats": ["svg", "pdf"], "font_size": 9, "extra": {"a": 1}})],
    )
    value = resolved.value
    assert value.template == Path("templates/base.docx") and isinstance(value.template, Path)
    assert value.formats == ("svg", "pdf") and isinstance(value.formats, tuple)
    assert value.font_size == 9.0 and isinstance(value.font_size, float)
    assert value.extra == {"a": 1}
    kept = resolve_config(RenderConfig, [ConfigLayer("project", {"template": Path("t.docx"), "formats": ("png",), "note": [1, "x"]})])
    assert kept.value.template == Path("t.docx") and kept.value.formats == ("png",) and kept.value.note == [1, "x"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("dpi", "300"),
        ("dpi", 300.0),
        ("dpi", True),
        ("font_size", "10"),
        ("font_size", True),
        ("line_numbers", 1),
        ("line_numbers", "true"),
        ("columns", 2),
        ("columns", None),
        ("figure_span", "wide"),
        ("template", 5),
        ("template", ""),
        ("formats", "svg"),
        ("formats", ["svg", 1]),
        ("formats", {"svg"}),
        ("size", [8.5]),
        ("size", [8.5, "6"]),
        ("title", 3),
        ("extra", {"a": "1"}),
        ("extra", [1]),
    ],
)
def test_wrong_types_are_errors_that_name_the_key(key: str, value: object) -> None:
    with pytest.raises(ValueError) as error:
        resolve_config(RenderConfig, [ConfigLayer("target", {key: value}, source="target main")])
    message = str(error.value)
    assert f"config key {key!r}" in message and "'target'" in message and "expected" in message


def test_required_keys_without_a_default() -> None:
    with pytest.raises(ValueError, match="missing required key\\(s\\): target"):
        resolve_config(RequiredConfig, [ConfigLayer("project", {"retries": 2})])
    resolved = resolve_config(RequiredConfig, [ConfigLayer("target", {"target": "main"})])
    assert resolved.value == RequiredConfig("main") and resolved.origins == {"target": "target", "retries": "backend-default"}


def test_schema_must_be_a_frozen_dataclass_with_resolvable_annotations() -> None:
    with pytest.raises(TypeError, match="must be a dataclass type"):
        resolve_config(dict, [])
    with pytest.raises(TypeError, match="must be a dataclass type"):
        resolve_config(RenderConfig(), [])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="MutableConfig must be a frozen dataclass"):
        resolve_config(MutableConfig, [])
    with pytest.raises(TypeError, match="cannot resolve the annotations of config schema UnresolvableConfig"):
        resolve_config(UnresolvableConfig, [])


def test_manifest_is_json_safe_portable_and_digested() -> None:
    resolved = resolve_config(
        RenderConfig,
        [
            ConfigLayer("project", {"template": "templates\\base.docx", "formats": ["svg", "pdf"], "size": [8.5, 6.0]}),
            ConfigLayer("override", {"dpi": 72}),
        ],
    )
    manifest = resolved.to_manifest()
    assert set(manifest) == {"values", "origins", "digest"}
    assert manifest["values"] == {
        "columns": "one", "figure_span": "column", "font_size": 10.0, "dpi": 72, "line_numbers": False,
        "template": "templates/base.docx", "stylesheet": None, "formats": ["svg", "pdf"], "size": [8.5, 6.0],
        "title": None, "extra": {}, "note": None,
    }
    assert manifest["origins"]["dpi"] == "override" and manifest["origins"]["template"] == "project"
    assert is_digest(manifest["digest"]) and manifest["digest"] == digest_json(manifest["values"]) == resolved.digest
    # The same values reached through different layers have the same digest.
    same = resolve_config(
        RenderConfig,
        [ConfigLayer("target", {"template": "templates/base.docx", "formats": ("svg", "pdf"), "size": (8.5, 6.0), "dpi": 72})],
    )
    assert same.digest == resolved.digest and same.origins != resolved.origins
    assert resolve_config(RenderConfig, [ConfigLayer("override", {"dpi": 73})]).digest != resolved.digest


@pytest.mark.parametrize(
    "location",
    ["/home/someone/templates/base.docx", "C:\\Users\\someone\\templates\\base.docx", "c:/templates/base.docx", "\\\\server\\share\\base.docx"],
)
def test_manifest_never_records_an_absolute_path(location: str) -> None:
    resolved = resolve_config(RenderConfig, [ConfigLayer("project", {"template": location, "title": location, "note": [location]})])
    manifest = resolved.to_manifest()
    assert manifest["values"]["template"] == "<absolute-path>"
    assert manifest["values"]["title"] == "<absolute-path>"
    assert manifest["values"]["note"] == ["<absolute-path>"]
    assert "someone" not in str(manifest) and "server" not in str(manifest)
    # The resolved value itself is untouched; only the record is redacted.
    assert resolved.value.title == location


def test_manifest_refuses_values_it_cannot_record() -> None:
    resolved = resolve_config(RenderConfig, [ConfigLayer("project", {"note": object()})])
    with pytest.raises(ValueError, match="config key 'note' holds a object"):
        resolved.to_manifest()
    resolved = resolve_config(RenderConfig, [ConfigLayer("project", {"note": float("nan")})])
    with pytest.raises(ValueError, match=r"\$\.note"):
        resolved.to_manifest()
