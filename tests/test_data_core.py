"""Registry, payload loaders, selectors and quantity formatting of ``docforge.data``."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from docforge.data import (
    Conversion,
    DataArtifact,
    DataError,
    DataRegistry,
    Quantity,
    Table,
    format_pointer,
    format_quantity,
    load_registry,
    parse_payload,
    parse_pointer,
    parse_table_selector,
    quantity_parts,
    read_registry,
    register_format,
    row_selector,
    select_pointer,
    select_table,
    selectors_overlap,
    validate_unit,
    write_registry,
)


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(DataError) as caught:
        call(*args, **kwargs)
    assert caught.value.diagnostic.code == caught.value.code
    return caught.value.code


# --- units and quantities ---------------------------------------------------

@pytest.mark.parametrize("unit", ["eV", "kJ/mol", "J/(mol·K)", "m s^-1", "cm⁻¹", "°C", "%", "1/s", "µm", "kg·m²/s²"])
def test_valid_units_are_returned_unchanged(unit: str) -> None:
    assert validate_unit(unit) == unit


@pytest.mark.parametrize(
    "unit", ["", "e V^^", "J/mol/K", "J/mol·K", "m^0", "m^+2", "2m", " eV", "eV ", "m  s", "1", "m^-", "kg*m", 3],
)
def test_invalid_units_are_rejected(unit: object) -> None:
    assert _code(validate_unit, unit) == "data.unit_invalid"


def test_quantity_refuses_bad_unit_and_bad_numbers() -> None:
    assert _code(Quantity, "1", "e V^^") == "data.unit_invalid"
    assert _code(Quantity, "1", "eV", "-0.1") == "data.quantity_invalid"
    assert _code(Quantity, "NaN") == "data.quantity_invalid"
    assert _code(Quantity, "1_000") == "data.quantity_invalid"
    assert _code(Quantity, True) == "data.quantity_invalid"
    assert Quantity(0.1).value == Decimal("0.1")


def test_uncertainty_notations_and_unit_display() -> None:
    quantity = Quantity("1.2345", "eV", "0.0051")
    assert format_quantity(quantity, decimals=3) == "(1.234 ± 0.005) eV"
    assert format_quantity(quantity, decimals=3, uncertainty="parenthesis") == "1.234(5) eV"
    assert format_quantity(quantity, decimals=3, uncertainty="none") == "1.234 eV"
    assert format_quantity(quantity, decimals=3, unit=False) == "1.234 ± 0.005"
    parts = quantity_parts(quantity, decimals=3)
    assert (parts.value, parts.uncertainty, parts.unit, parts.notation) == ("1.234", "0.005", "eV", "plus-minus")
    assert format_quantity(Quantity("12.3", "", "1.5"), uncertainty="parenthesis") == "12.3(1.5)"
    assert format_quantity(Quantity("12345", "", "678"), sig_figs=3, uncertainty="parenthesis") == "12300(700)"


def test_rounding_is_half_even_on_decimal_digits() -> None:
    assert format_quantity(Quantity("0.125"), decimals=2) == "0.12"
    assert format_quantity(Quantity("0.135"), decimals=2) == "0.14"
    assert format_quantity(Quantity("2.5"), decimals=0) == "2"
    assert format_quantity(Quantity("-0.004"), decimals=2) == "-0.00"


def test_significant_figures() -> None:
    assert format_quantity(Quantity("9.96"), sig_figs=2) == "10"
    assert format_quantity(Quantity("12345"), sig_figs=2) == "12000"
    assert format_quantity(Quantity("0.001234"), sig_figs=2) == "0.0012"


def test_without_rounding_every_stored_digit_is_kept() -> None:
    assert format_quantity(Quantity("1.230")) == "1.230"
    assert format_quantity(Quantity("1.2", "", "0.05")) == "1.20 ± 0.05"
    assert format_quantity(Quantity("1.2", "", "0.05"), uncertainty="parenthesis") == "1.20(5)"


def test_formatting_refusals() -> None:
    quantity = Quantity("1.234", "", "0.0004")
    assert _code(format_quantity, quantity, decimals=2) == "data.format_options"
    assert _code(format_quantity, quantity, decimals=2, sig_figs=2) == "data.format_options"
    assert _code(format_quantity, quantity, uncertainty="brackets") == "data.format_options"
    assert _code(format_quantity, quantity, decimals=True) == "data.format_options"
    assert _code(format_quantity, Quantity("1e200"), decimals=1) == "data.format_options"


def test_display_in_another_unit_needs_a_declared_conversion() -> None:
    quantity = Quantity("1.2345", "eV", "0.0051")
    declared = [Conversion("eV", "meV", "1000"), Conversion("°C", "K", "1", "273.15")]
    assert format_quantity(quantity, unit="meV", decimals=1, conversions=declared) == "(1234.5 ± 5.1) meV"
    assert format_quantity(quantity, unit="eV", decimals=2, conversions=declared) == "(1.23 ± 0.01) eV"
    assert format_quantity(Quantity("25.0", "°C", "0.5"), unit="K", decimals=1, conversions=declared) == "(298.2 ± 0.5) K"
    assert _code(format_quantity, quantity, unit="J", decimals=1, conversions=declared) == "data.conversion_undeclared"
    # The inverse direction was not declared, and a conversion must state its rounding.
    assert _code(format_quantity, Quantity("1", "meV"), unit="eV", decimals=1, conversions=declared) == "data.conversion_undeclared"
    assert _code(format_quantity, quantity, unit="meV", conversions=declared) == "data.format_options"


# --- selectors --------------------------------------------------------------

def test_json_pointer_parsing_and_selection() -> None:
    assert parse_pointer("/a~1b/0") == ("a/b", "0")
    assert format_pointer(("a/b", "~x")) == "/a~1b/~0x"
    assert parse_pointer("") == ()
    assert _code(parse_pointer, "a/b") == "data.selector_syntax"
    assert _code(parse_pointer, "/a~2") == "data.selector_syntax"
    tree = {"results": {"barrier": {"value": 1}}, "list": [1, 2]}
    assert select_pointer(tree, ("results", "barrier", "value"), label="data:x") == 1
    assert select_pointer(tree, ("list", "1"), label="data:x") == 2
    assert _code(select_pointer, tree, ("nope",), label="data:x") == "data.selector_no_match"
    assert _code(select_pointer, tree, ("list", "5"), label="data:x") == "data.selector_no_match"
    assert _code(select_pointer, tree, ("list", "01"), label="data:x") == "data.selector_no_match"
    assert _code(select_pointer, tree, ("results", "barrier", "value", "x"), label="data:x") == "data.selector_scalar"


def _table() -> Table:
    return Table(("sample", "rep", "energy"), ("sample", "rep"), (("a", "1", 1), ("a", "2", 2), ("b", "1", 3)))


def _select(selector: str):
    return select_table(_table(), parse_table_selector(selector, label="data:t"), label=f"data:t#{selector}")


def test_table_selectors_address_records_by_key() -> None:
    cell = _select("row[sample=a,rep=2]/energy")
    assert cell.selector.kind == "cell" and cell.rows == (("a", "2", 2),) and cell.keys == ({"sample": "a", "rep": "2"},)
    assert _select("row[sample=b]").rows == (("b", "1", 3),)
    column = _select("column/energy")
    assert len(column.rows) == 3 and column.keys[2] == {"sample": "b", "rep": "1"}


def test_table_selector_refusals_name_the_reference() -> None:
    with pytest.raises(DataError) as caught:
        _select("row[sample=a]")
    assert caught.value.code == "data.selector_ambiguous" and "data:t#row[sample=a]" in str(caught.value)
    assert _code(_select, "row[sample=z]") == "data.selector_no_match"
    assert _code(_select, "row[energy=1]") == "data.selector_key"
    assert _code(_select, "row[nope=1]") == "data.selector_column"
    assert _code(_select, "row[sample=b]/nope") == "data.selector_column"
    assert _code(_select, "column/nope") == "data.selector_column"
    for positional in ("row[3]", "rows/3", "row[sample=a", "row[sample=a]energy", "row[sample=a,sample=b]", "column/"):
        assert _code(_select, positional) == "data.selector_syntax"


def test_row_selector_quotes_and_round_trips() -> None:
    text = row_selector({"sample": "a,b", "rep": "1"}, "energy")
    assert text == 'row[sample="a,b",rep=1]/energy'
    parsed = parse_table_selector(text)
    assert parsed.conditions == (("sample", "a,b"), ("rep", "1")) and parsed.column == "energy"
    assert parse_table_selector(row_selector({"k": 'say "x"'})).conditions == (("k", 'say "x"'),)


def test_selector_overlap_is_conservative() -> None:
    assert selectors_overlap("json", "/a", "/a/b") and not selectors_overlap("json", "/a/b", "/a/c")
    assert selectors_overlap("table", "row[sample=a]/energy", "column/energy")
    assert not selectors_overlap("table", "row[sample=a]/energy", "row[sample=b]/energy")
    assert not selectors_overlap("table", "row[sample=a]/energy", "column/other")
    assert selectors_overlap("table", "garbage", "column/x") and selectors_overlap("other", "x", "y")
    assert selectors_overlap("json", "", "/a")


# --- payloads ---------------------------------------------------------------

def test_table_payload_keeps_keys_as_text_and_numbers_exact() -> None:
    artifact = DataArtifact("t", "t.csv", "table", key=("sample",))
    table = parse_payload(artifact, b"sample,energy,note\na1,1.50,ok\n007,2,\n")
    assert table.rows == (("a1", Decimal("1.50"), "ok"), ("007", 2, None))
    assert str(table.rows[0][1]) == "1.50"
    tsv = DataArtifact("u", "u.tsv", "table", key=("sample",))
    assert parse_payload(tsv, b"sample\tenergy\na1\t1,5\n").rows == (("a1", "1,5"),)


@pytest.mark.parametrize(
    "payload",
    [b"sample,energy\na1\n", b"sample,energy\na,1\na,2\n", b"sample,energy\n,1\n", b"other,energy\na,1\n", b"", b"\xff\xfe"],
)
def test_corrupt_tables_are_rejected(payload: bytes) -> None:
    artifact = DataArtifact("t", "t.csv", "table", key=("sample",))
    assert _code(parse_payload, artifact, payload) == "data.corrupt"


def test_json_payload_is_strict_and_exact() -> None:
    artifact = DataArtifact("j", "j.json", "json")
    assert str(parse_payload(artifact, b'{"a": 1.230}')["a"]) == "1.230"
    for payload in (b"{", b'{"a": 1, "a": 2}', b'{"a": NaN}', b"\xff"):
        assert _code(parse_payload, artifact, payload) == "data.corrupt"


def test_formats_come_from_registered_loaders_only() -> None:
    artifact = DataArtifact("x", "x.txt", "word-list")
    assert _code(parse_payload, artifact, b"a b") == "data.format_unknown"
    register_format("word-list", lambda payload, _artifact: payload.decode("utf-8").split())
    assert parse_payload(artifact, b"a b") == ["a", "b"]
    with pytest.raises(ValueError):
        register_format("word-list", lambda payload, _artifact: [])
    with pytest.raises(ValueError):
        register_format("json", lambda payload, _artifact: [])
    undeclared = DataArtifact("t", "t.csv", "table", key=("sample",), units={"nope": "eV"})
    assert _code(parse_payload, undeclared, b"sample,energy\na,1\n") == "data.registry_invalid"


# --- declarations and the registry file ---------------------------------------

@pytest.mark.parametrize("path", ["../x.json", "a/../../x.json", "/etc/x.json", "C:/x.json", "C:\\x.json", "", "a\nb.json"])
def test_artifact_paths_must_stay_in_the_workspace(path: str) -> None:
    assert _code(DataArtifact, "a", path, "json") == "data.registry_invalid"


def test_artifact_declaration_rules() -> None:
    assert _code(DataArtifact, "Bad Id", "a.json", "json") == "data.registry_invalid"
    assert _code(DataArtifact, "a", "a.csv", "table") == "data.registry_invalid"
    assert _code(DataArtifact, "a", "a.json", "json", key=("x",)) == "data.registry_invalid"
    assert _code(DataArtifact, "a", "a.json", "json", units={"/v": "e V^^"}) == "data.unit_invalid"
    assert _code(DataArtifact, "a", "a.json", "json", units={"v": "eV"}) == "data.selector_syntax"
    assert _code(DataArtifact, "a", "a.json", "json", receipt="a.json") == "data.registry_invalid"
    assert _code(DataArtifact.from_dict, {"id": "a", "path": "a.json", "format": "json", "extra": 1}) == "data.registry_invalid"
    first = DataArtifact("a", "data\\a.csv", "table", key=["sample"], units={"energy": "eV"})
    assert first.path == "data/a.csv" and first.key == ("sample",) and str(first.ref) == "data:a"
    assert first.version_schema() != first.with_changes(units={"energy": "meV"}).version_schema()
    assert DataArtifact.from_dict(first.to_dict()) == first


def _registry() -> DataRegistry:
    return DataRegistry(
        (
            DataArtifact("result.metric", "data/result.json", "json", units={"/barrier": "eV"}, receipt="data/result.json.receipt.json"),
            DataArtifact("raw.samples", "data/raw.csv", "table", key=("sample",), role="observation", description="per-sample readings"),
        ),
        (Conversion("eV", "meV", "1000"),),
    )


def test_registry_round_trips_through_its_file(tmp_path: Path) -> None:
    registry = _registry()
    assert registry.ids == ("raw.samples", "result.metric")
    assert DataRegistry.from_dict(registry.to_dict()) == registry
    assert load_registry(tmp_path) == DataRegistry()
    with pytest.raises(FileNotFoundError):
        read_registry(tmp_path)
    write_registry(tmp_path, registry)
    assert read_registry(tmp_path) == registry
    assert registry.get("raw.samples").role == "observation" and registry.find_path("data/result.json").id == "result.metric"
    assert _code(registry.get, "nope") == "data.unknown_artifact"
    changed = DataRegistry(registry.artifacts, (Conversion("eV", "meV", "1000.5"),))
    assert changed.conversions_digest != registry.conversions_digest
    replaced = registry.with_artifact(DataArtifact("raw.samples", "data/raw2.csv", "table", key=("sample",)))
    assert replaced.get("raw.samples").path == "data/raw2.csv" and len(replaced.artifacts) == 2


def test_registry_refusals(tmp_path: Path) -> None:
    one = DataArtifact("a", "a.json", "json")
    assert _code(DataRegistry, (one, one)) == "data.registry_invalid"
    assert _code(DataRegistry, (one, DataArtifact("b", "a.json", "json"))) == "data.registry_invalid"
    assert _code(DataRegistry, (one, DataArtifact("b", "b.json", "json", receipt="a.json"))) == "data.registry_invalid"
    assert _code(DataRegistry, (), (Conversion("eV", "meV", "1000"), Conversion("eV", "meV", "999"))) == "data.registry_invalid"
    assert _code(Conversion, "eV", "meV", "0") == "data.registry_invalid"
    assert _code(read_registry, tmp_path, "../registry.json") == "data.path"
    (tmp_path / "docforge.data.json").write_bytes(b'{"schema": "docforge.data.v1", "artifacts": [], "artifacts": []}')
    assert _code(read_registry, tmp_path) == "data.registry_invalid"
    (tmp_path / "docforge.data.json").write_bytes(b'{"schema": "docforge.data.v0", "artifacts": []}')
    assert _code(read_registry, tmp_path) == "data.registry_invalid"
    (tmp_path / "docforge.data.json").write_bytes(
        b'{"schema": "docforge.data.v1", "artifacts": [{"id": "a", "path": "../../outside.json", "format": "json"}]}'
    )
    assert _code(read_registry, tmp_path) == "data.registry_invalid"


def test_yaml_registry_is_accepted_when_pyyaml_is_present(tmp_path: Path) -> None:
    pytest.importorskip("yaml")
    registry = _registry()
    write_registry(tmp_path, registry, "registry.yaml")
    assert read_registry(tmp_path, "registry.yaml") == registry
    (tmp_path / "dup.yml").write_text("schema: docforge.data.v1\nartifacts: []\nartifacts: []\n", encoding="utf-8")
    assert _code(read_registry, tmp_path, "dup.yml") == "data.registry_invalid"


def test_keyed_lookup_agrees_with_a_scan_for_complete_and_partial_keys() -> None:
    table = Table(("a", "v", "b"), ("a", "b"), tuple((str(i % 7), i, str(i)) for i in range(50)))
    for row in table.rows:
        for selector in (f"row[a={row[0]},b={row[2]}]/v", f"row[b={row[2]},a={row[0]}]/v", f"row[b={row[2]}]/v"):
            assert select_table(table, parse_table_selector(selector), label="t").rows == (row,)
        assert table.find({"b": row[2], "a": row[0]}) == row
    assert _code(select_table, table, parse_table_selector("row[a=1,b=2]"), label="t") == "data.selector_no_match"
    assert _code(select_table, table, parse_table_selector("row[a=1]"), label="t") == "data.selector_ambiguous"
    with pytest.raises(ValueError, match="every key column"):
        table.find({"a": "1"})
