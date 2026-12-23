"""scripts/manual.py, which builds the report page for files captured by hand"""

import hashlib
import runpy
import shutil
from pathlib import Path

import pytest

SCRIPT = str(Path(__file__).parents[1] / "scripts" / "manual.py")


def run_script(folder, monkeypatch):
    monkeypatch.setattr("sys.argv", ["manual.py", str(folder), "ENTRY1"])
    runpy.run_path(SCRIPT, run_name="__main__")


def test_page_has_the_originals_hash(tmp_path, monkeypatch):
    (tmp_path / "video.mp4").write_bytes(b"original")
    run_script(tmp_path, monkeypatch)
    page = next((tmp_path / "output").glob("*.html")).read_text()
    assert hashlib.sha256(b"original").hexdigest() in page


def test_a_bad_copy_stops_without_a_page(tmp_path, monkeypatch):
    (tmp_path / "video.mp4").write_bytes(b"original")
    monkeypatch.setattr(shutil, "copy2", lambda src, dst: Path(dst).write_bytes(b"damaged"))
    with pytest.raises(SystemExit, match="doesn't match the original"):
        run_script(tmp_path, monkeypatch)
    assert not list((tmp_path / "output").glob("*.html"))
