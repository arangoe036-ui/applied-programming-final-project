"""The `crux` command: one-line errors for wrong input, and the one-command end-to-end run."""
from __future__ import annotations

import pytest

from crux.cli import main


@pytest.mark.parametrize("argv", [
    ["ingest", "no/such/folder"],
    ["evaluate", "no/such/folder"],
    ["score", "no/such/folder"],
    ["ask", "no/such/folder", "Who is overloaded?"],
    ["trace", "no/such/folder", "hr_db", "tasks", "1"],
])
def test_missing_folder_is_a_one_line_error(argv, capsys):
    assert main(argv) == 1
    err = capsys.readouterr().err
    assert err.startswith("crux: error:")
    assert "Traceback" not in err
    assert "such" in err  # the path is named (with / or \\ depending on the OS)


def test_evaluate_before_ingest_says_what_to_run(tmp_path, capsys):
    (tmp_path / "sources").mkdir()
    (tmp_path / "ground_truth").mkdir()
    assert main(["evaluate", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "pipeline database not found" in err
    assert "crux ingest" in err


def test_unexpected_errors_are_one_line_unless_debugging(tmp_path, capsys, monkeypatch):
    bad = tmp_path / "broken.duckdb"
    bad.write_text("not a database")
    monkeypatch.delenv("CRUX_DEBUG", raising=False)
    assert main(["ask", str(bad), "Who is overloaded?"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("crux: error:") and "CRUX_DEBUG=1" in err
    monkeypatch.setenv("CRUX_DEBUG", "1")
    with pytest.raises(Exception):
        main(["ask", str(bad), "Who is overloaded?"])


def test_run_end_to_end_small(tmp_path, capsys, monkeypatch):
    """generate -> ingest -> evaluate with no manual step, from a folder outside the repository."""
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "company"
    assert main(["run", "--scale", "0.2", "--out", str(out), "--no-score"]) == 0
    printed = capsys.readouterr().out
    for step in ("[1/4] generate", "[2/4] ingest", "[3/4] evaluate"):
        assert step in printed
    assert (out / "sources").is_dir() and (out / "ground_truth").is_dir()
    assert (out / "pipeline" / "crux.duckdb").is_file()
    assert (out / "evaluation").is_dir()
    assert "originals unchanged: True" in printed
