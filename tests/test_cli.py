import pytest

from fake_notion import FakeNotion, paragraph

from notion_graph import Parser, cli


def run_cli(monkeypatch, tmp_path, fake, page_id):
    parser = Parser("2022-06-28", "secret")
    parser._notion = fake
    monkeypatch.setattr(cli, "Parser", lambda version, token: parser)
    monkeypatch.setattr("sys.argv", ["notion-graph", "-p", page_id, "-t", "secret",
                                     "-o", str(tmp_path / "graph.html")])
    cli.main()


def test_cli_writes_the_graph(monkeypatch, tmp_path):
    fake = FakeNotion()
    fake.add_page("root", title="Root", blocks=[paragraph("p1")])

    run_cli(monkeypatch, tmp_path, fake, "root")

    assert (tmp_path / "graph.html").read_text(encoding="utf-8").count("open page") == 1


def test_cli_fails_when_the_root_cannot_be_read(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        run_cli(monkeypatch, tmp_path, FakeNotion(), "missing")

    assert exit_info.value.code == 1
    assert "Could not read the root 'missing'" in capsys.readouterr().err
    assert not (tmp_path / "graph.html").exists()
