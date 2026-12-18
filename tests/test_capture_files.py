import builtins
import io
from hashlib import sha256
from pathlib import Path

import pytest

from docforge.provenance.capture import capture_files


def test_capture(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    src = root / "a"
    src.write_bytes(b"a")
    with capture_files(root, Path(__file__)) as receipt:
        with open(root / "b", "wb") as out:
            out.write(src.read_bytes())
        (tmp_path / "private").write_bytes(b"outside")
        with pytest.raises(FileNotFoundError):
            (root / "missing").read_bytes()
        with pytest.raises(RuntimeError):
            with capture_files(root, Path(__file__)):
                pass
    assert receipt["inputs"] == {"a": sha256(b"a").hexdigest()}
    assert receipt["outputs"] == {"b": sha256(b"a").hexdigest()}
    assert str(tmp_path) not in str(receipt)


def test_abort(tmp_path):
    original = builtins.open, io.open
    with pytest.raises(RuntimeError):
        with capture_files(tmp_path, Path(__file__)) as receipt:
            raise RuntimeError
    assert not receipt
    assert original == (builtins.open, io.open)


def test_in_place(tmp_path):
    src = tmp_path / "a"
    src.write_bytes(b"x")
    with capture_files(tmp_path, Path(__file__)) as receipt:
        with src.open("ab") as stream:
            stream.write(b"y")
    assert receipt["inputs"]["a"] == sha256(b"x").hexdigest()
    assert receipt["outputs"]["a"] == sha256(b"xy").hexdigest()
