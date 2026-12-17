import pytest

from docforge.bibliography.formatters import markdown, plain
from docforge.bibliography.model import BibliographyEntry


@pytest.mark.parametrize("render", [markdown, plain])
@pytest.mark.parametrize("fields, expected", [
    ({"page_start": 101, "page_end": 110}, "101–110"),
    ({"page_start": "S1", "page_end": "S3"}, "S1–S3"),
    ({"page_start": 7, "page_end": 7}, "7"),
    ({"article_number": "012345"}, "012345"),
])
def test_structured_pagination(render, fields, expected):
    entry = BibliographyEntry.from_mapping("key", {
        "authors": ["Author"], "year": 2025, "journal": "Journal", **fields
    })
    assert expected in render(entry)
    assert "7–7" not in render(entry)


@pytest.mark.parametrize("fields", [{"page_end": 3}, {"page_start": 1, "article_number": 2}])
def test_invalid_pagination(fields):
    with pytest.raises(ValueError):
        plain(BibliographyEntry.from_mapping("key", {"authors": ["Author"], **fields}))
