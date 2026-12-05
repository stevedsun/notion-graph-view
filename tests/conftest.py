import pytest

from fake_notion import FakeNotion


@pytest.fixture
def parser(monkeypatch):
    from notion_graph import Parser

    fake = FakeNotion()
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    instance = Parser("2022-06-28", "secret")
    instance._notion = fake
    return instance, fake
