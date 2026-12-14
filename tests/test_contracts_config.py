"""Layered configuration: precedence, key and type checks, manifest rendering."""

from __future__ import annotations

import collections.abc
import enum
import typing
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, make_dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal, Optional, TypeVar

import pytest

from docforge.contracts import CONFIG_LAYERS, ConfigLayer, ResolvedConfig, digest_json, is_digest, resolve_config


class RecordOptions(typing.TypedDict):
    count: int


class BackendOptions(typing.Protocol):
    def render(self) -> None: ...


@pytest.mark.parametrize("hint", [Path | str, str | Path | None, RecordOptions | None, BackendOptions | None])
def test_ambiguous_or_uncheckable_schema_fails_before_reading_layers(hint):
    schema = make_dataclass("Settings", [("options", hint, None)], frozen=True)
    with pytest.raises(TypeError, match="config key 'options'"):
        resolve_config(schema, [])


def test_backported_typed_dict_rejected_before_reading_layers():
    extensions = pytest.importorskip("typing_extensions")
    record = extensions.TypedDict("ConfigRecord", {"count": int})
    schema = make_dataclass("Settings", [("options", record | None, None)], frozen=True)
    with pytest.raises(TypeError, match="config key 'options'"):
        resolve_config(schema, [])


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


class Mode(enum.Enum):
    DRAFT = "draft"
    STRICT = "strict"


@dataclass(frozen=True)
class CollectionConfig:
    formats: Sequence[str] = ()
    tags: frozenset[int] = frozenset()
    kinds: set[str] = field(default_factory=set)
    names: list[str] = field(default_factory=list)
    sizes: typing.Sequence[tuple[int, int]] = ()
    anything: Sequence = ()
    labels: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    mode: Mode = Mode.DRAFT


def one_field_schema(annotation: object) -> type:
    """A frozen dataclass with one defaulted field, built from a real annotation object."""

    return make_dataclass("OneField", [("value", annotation, field(default=None))], frozen=True)


def test_collection_elements_are_checked() -> None:
    resolved = resolve_config(
        CollectionConfig,
        [ConfigLayer("project", {
            "formats": ["svg", "pdf"], "tags": frozenset({2, 1}), "kinds": {"a"}, "names": ["x"],
            "sizes": ([1, 2], (3, 4)), "anything": [1, "x"], "labels": {"a": ["b", "c"]}, "mode": Mode.STRICT,
        })],
    )
    value = resolved.value
    # A Sequence keeps the container it was given; its elements are still fitted.
    assert value.formats == ["svg", "pdf"] and value.sizes == ((1, 2), (3, 4)) and value.anything == [1, "x"]
    assert value.tags == frozenset({1, 2}) and value.kinds == {"a"} and value.names == ["x"]
    assert value.labels == {"a": ("b", "c")} and value.mode is Mode.STRICT
    manifest = resolved.to_manifest()["values"]
    assert manifest["tags"] == [1, 2] and manifest["mode"] == "strict" and manifest["sizes"] == [[1, 2], [3, 4]]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("formats", "svg"),           # a bare string is not a sequence of strings
        ("formats", b"svg"),
        ("formats", [1, 2]),
        ("formats", {"svg"}),
        ("tags", frozenset({"a"})),
        ("tags", {1}),                # a set is not a frozenset
        ("tags", [1]),
        ("kinds", {1}),
        ("kinds", frozenset({"a"})),
        ("kinds", "a"),
        ("names", ("x",)),            # tuple to list is not one of the conversions
        ("names", [1]),
        ("names", "x"),
        ("sizes", [(1, "2")]),
        ("sizes", [(1, 2, 3)]),
        ("anything", "text"),
        ("labels", {"a": "b"}),
        ("labels", {1: ["b"]}),
        ("mode", "strict"),
    ],
)
def test_wrong_collection_values_are_errors_that_name_the_key(key: str, value: object) -> None:
    with pytest.raises(ValueError) as error:
        resolve_config(CollectionConfig, [ConfigLayer("project", {key: value})])
    assert f"config key {key!r} in layer 'project': expected" in str(error.value)


@pytest.mark.parametrize(
    "annotation",
    [
        Iterable[str],
        typing.Iterable,
        collections.abc.Iterable,
        collections.abc.Collection,
        collections.abc.MutableSequence,
        Callable[[int], int],
        typing.Type[int],
        Unbound,
        dict[int, str],
        Mapping[Path, str],
        list[Iterable[str]],
        tuple[Unbound, ...],
        typing.Optional[Iterable[str]],
        Mapping[str, Callable[[], None]],
    ],
)
def test_schemas_with_annotations_that_cannot_be_checked_are_refused(annotation: object) -> None:
    schema = one_field_schema(annotation)
    # Refused for the schema itself, whether or not a layer sets the key.
    for layers in ([], [ConfigLayer("project", {"value": None})]):
        with pytest.raises(TypeError, match="config key 'value' of OneField: unsupported config annotation"):
            resolve_config(schema, layers)


def test_int_to_float_is_applied_only_when_exact() -> None:
    schema = one_field_schema(float)
    assert resolve_config(schema, [ConfigLayer("project", {"value": 2**53})]).value.value == float(2**53)
    with pytest.raises(ValueError, match="config key 'value' in layer 'project': expected float, got int .*no exact float value"):
        resolve_config(schema, [ConfigLayer("project", {"value": 2**53 + 1})])
    with pytest.raises(ValueError, match="config key 'value' in layer 'project': expected float, got int .*too large for a float"):
        resolve_config(schema, [ConfigLayer("project", {"value": 10**400})])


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
    assert set(manifest) == {"values", "origins", "digest", "redacted"}
    assert manifest["values"] == {
        "columns": "one", "figure_span": "column", "font_size": 10.0, "dpi": 72, "line_numbers": False,
        "template": "templates/base.docx", "stylesheet": None, "formats": ["svg", "pdf"], "size": [8.5, 6.0],
        "title": None, "extra": {}, "note": None,
    }
    assert manifest["origins"]["dpi"] == "override" and manifest["origins"]["template"] == "project"
    # Nothing was redacted, so the recorded values are exactly what the digest covers.
    assert manifest["redacted"] == []
    assert is_digest(manifest["digest"]) and manifest["digest"] == digest_json(manifest["values"]) == resolved.digest
    # The same values reached through different layers have the same digest.
    same = resolve_config(
        RenderConfig,
        [ConfigLayer("target", {"template": "templates/base.docx", "formats": ("svg", "pdf"), "size": (8.5, 6.0), "dpi": 72})],
    )
    assert same.digest == resolved.digest and same.origins != resolved.origins
    assert resolve_config(RenderConfig, [ConfigLayer("override", {"dpi": 73})]).digest != resolved.digest


def test_relative_paths_are_portable_and_digest_the_same_for_both_separators() -> None:
    backslash = resolve_config(RenderConfig, [ConfigLayer("project", {"template": "templates\\journal\\base.docx"})])
    slash = resolve_config(RenderConfig, [ConfigLayer("project", {"template": "templates/journal/base.docx"})])
    as_path = resolve_config(RenderConfig, [ConfigLayer("project", {"template": Path("templates") / "journal" / "base.docx"})])
    for resolved in (backslash, slash, as_path):
        manifest = resolved.to_manifest()
        assert manifest["values"]["template"] == "templates/journal/base.docx" and manifest["redacted"] == []
    assert backslash.digest == slash.digest == as_path.digest
    other = resolve_config(RenderConfig, [ConfigLayer("project", {"template": "templates/journal/other.docx"})])
    assert other.digest != slash.digest
    upward = resolve_config(RenderConfig, [ConfigLayer("project", {"template": "..\\shared\\base.docx"})]).to_manifest()
    assert upward["values"]["template"] == "../shared/base.docx" and upward["redacted"] == []


@dataclass(frozen=True)
class TextConfig:
    base_url: str = "/"
    script: str = "/static/math.js"
    row_end: str = "\\\\"
    xpath: str = "//w:p"
    drive_like: str = "C:\\not\\a\\path\\field"
    template: Path | None = None
    note: Any = None


def test_string_options_are_recorded_verbatim_and_change_the_digest() -> None:
    default = resolve_config(TextConfig, [])
    manifest = default.to_manifest()
    assert manifest["values"] == {
        "base_url": "/", "script": "/static/math.js", "row_end": "\\\\", "xpath": "//w:p",
        "drive_like": "C:\\not\\a\\path\\field", "template": None, "note": None,
    }
    assert manifest["redacted"] == [] and manifest["digest"] == digest_json(manifest["values"])
    changes = {
        "base_url": "/docs/", "script": "/cdn/other.js", "row_end": "\\\\[2pt]", "xpath": "//w:tbl",
        "drive_like": "D:\\other", "note": "file:///srv/project/x",
    }
    digests = {default.digest}
    for key, value in changes.items():
        changed = resolve_config(TextConfig, [ConfigLayer("project", {key: value})])
        record = changed.to_manifest()
        assert record["values"][key] == value and record["redacted"] == []
        digests.add(changed.digest)
    assert len(digests) == len(changes) + 1


def test_strings_and_keys_inside_values_are_verbatim_too() -> None:
    note = {"/srv/k": ["/a/b", "C:\\x", {"\\\\server\\share": "//w:p"}], "plain": ("/",)}
    manifest = resolve_config(TextConfig, [ConfigLayer("project", {"note": note})]).to_manifest()
    assert manifest["values"]["note"] == {"/srv/k": ["/a/b", "C:\\x", {"\\\\server\\share": "//w:p"}], "plain": ["/"]}
    assert manifest["redacted"] == []
    other = resolve_config(TextConfig, [ConfigLayer("project", {"note": {"/srv/other": []}})])
    assert other.digest != resolve_config(TextConfig, [ConfigLayer("project", {"note": {"/srv/k": []}})]).digest
    # A key must be a string; a path object as a key is refused, not rewritten.
    resolved = resolve_config(TextConfig, [ConfigLayer("project", {"note": {PurePosixPath("/srv/k"): 1}})])
    with pytest.raises(ValueError, match="config key 'note' holds a mapping with a non-string key"):
        resolved.to_manifest()
    with pytest.raises(ValueError, match="config key 'note' holds a mapping with a non-string key"):
        resolved.digest


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("/home/someone/templates/base.docx", "/home/another/templates/base.docx"),
        ("C:\\Users\\someone\\templates\\base.docx", "C:\\Users\\another\\templates\\base.docx"),
        ("c:/templates/base.docx", "d:/templates/base.docx"),
        ("\\\\server\\share\\base.docx", "\\\\server\\other\\base.docx"),
    ],
)
def test_absolute_paths_are_redacted_in_values_but_not_in_the_digest(first: str, second: str) -> None:
    one = resolve_config(TextConfig, [ConfigLayer("project", {"template": first})])
    two = resolve_config(TextConfig, [ConfigLayer("project", {"template": second})])
    for resolved in (one, two):
        manifest = resolved.to_manifest()
        assert manifest["values"]["template"] == "<absolute-path>"
        assert manifest["redacted"] == ["template"]
        assert "someone" not in str(manifest) and "another" not in str(manifest) and "server" not in str(manifest)
        # The reader is told that ``values`` is not what the digest was computed from.
        assert manifest["digest"] == resolved.digest != digest_json(manifest["values"])
    assert one.to_manifest()["values"] == two.to_manifest()["values"]
    assert one.digest != two.digest
    assert one.digest != resolve_config(TextConfig, []).digest
    # The resolved value itself is untouched; only the record is redacted.
    assert one.value.template == Path(first)


def test_path_objects_nested_in_values_are_treated_as_paths() -> None:
    note = {"inputs": [PureWindowsPath("C:/project/a.csv"), PurePosixPath("data/b.csv")], "root": PurePosixPath("/srv/project")}
    resolved = resolve_config(TextConfig, [ConfigLayer("project", {"note": note, "template": "templates/base.docx"})])
    manifest = resolved.to_manifest()
    assert manifest["values"]["note"] == {"inputs": ["<absolute-path>", "data/b.csv"], "root": "<absolute-path>"}
    assert manifest["values"]["template"] == "templates/base.docx"
    assert manifest["redacted"] == ["note"]
    moved = {**note, "root": PurePosixPath("/srv/elsewhere")}
    assert resolve_config(TextConfig, [ConfigLayer("project", {"note": moved, "template": "templates/base.docx"})]).digest != resolved.digest


def test_manifest_refuses_values_it_cannot_record() -> None:
    resolved = resolve_config(RenderConfig, [ConfigLayer("project", {"note": object()})])
    with pytest.raises(ValueError, match="config key 'note' holds a object"):
        resolved.to_manifest()
    resolved = resolve_config(RenderConfig, [ConfigLayer("project", {"note": float("nan")})])
    with pytest.raises(ValueError, match=r"\$\.note"):
        resolved.to_manifest()
