from hashlib import sha256
from pathlib import Path

import pytest

from docforge.provenance.capture import capture_files
from docforge.provenance.graph import EvidenceGraph
from docforge.provenance.lineage import Lineage


def test_chain(tmp_path):
    graph = EvidenceGraph()
    lineage = Lineage(graph)
    path = tmp_path / "data.csv"
    with capture_files(tmp_path, Path(__file__)) as first:
        path.write_bytes(b"x,y\n1,2\n1,2\n")
    with capture_files(tmp_path, Path(__file__)) as second:
        path.write_bytes(path.read_bytes())
    source = lineage.observe(first)
    digest = second["inputs"]["data.csv"]
    marks = lineage.series(tmp_path, path.name, "x", "y", digest)
    assert [m["selector"] for m in marks] == ["#row[2]/y", "#row[3]/y"]
    other = lineage.observe(second)
    assert graph.edges[0]["source"] == source
    assert graph.edges[1]["source"] == marks[0]["resource"]
    assert graph.edges[1]["target"] == other
    assert lineage.file(path.name, digest) != marks[0]["resource"]
    path.write_bytes(b"x,y\n1,9\n")
    with pytest.raises(ValueError, match="Stale"):
        lineage.series(tmp_path, path.name, "x", "y", digest)


@pytest.mark.parametrize("data", [b"x,x,y\n1,2,3", b"x,y\n1,nan", b"x,y", b"x,y\n1"])
def test_invalid(tmp_path, data):
    (tmp_path / "curve.csv").write_bytes(data)
    with pytest.raises(ValueError):
        Lineage(EvidenceGraph()).series(
            tmp_path, "curve.csv", "x", "y", sha256(data).hexdigest()
        )
