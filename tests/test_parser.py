import pytest
from notion_client import APIErrorCode, APIResponseError

from fake_notion import FakeNotion, api_error, block, database, mention, page, paragraph, rich

from notion_graph import GraphParseError, Parser

NODE, CHILD, TARGET, DB, ROW = "root", "child", "target", "db0000000000000000000000000000001", "row"


def links(parser):
    return {(edge.source, edge.target, edge.kind) for edge in parser.edges}


def ids(network):
    return {node["id"] for node in network.nodes}


def test_contains_and_reference_edges_are_told_apart(parser):
    subject, fake = parser
    fake.add_page(NODE, blocks=[
        block(CHILD, "child_page", {"title": "Child"}),
        paragraph("p1", rich("see "), mention(TARGET)),
        block("l1", "link_to_page", {"type": "page_id", "page_id": "child"}),
    ], title="Root")
    fake.add_page(CHILD, title="Child", blocks=[
        block("c1", "column_list", children=[block("c2", "column", children=[
            block("t1", "toggle", {"rich_text": [mention(NODE)]}, children=[paragraph("p2", mention(CHILD))]),
        ])]),
        block("table", "table", children=[block("r1", "table_row", {"cells": [[rich("a"), mention(TARGET)]]})]),
    ])
    fake.add_page(TARGET, title="Target")

    network = subject.parse(NODE)

    assert links(subject) == {
        (NODE, CHILD, "contains"), (NODE, CHILD, "reference"),
        (NODE, TARGET, "reference"), (CHILD, NODE, "reference"), (CHILD, TARGET, "reference"),
    }
    nodes = {node.id: node for node in subject.nodes}
    assert nodes[CHILD].title == "Child" and nodes[CHILD].kind == "page"
    assert nodes[TARGET].url == f"https://notion.so/{TARGET}"
    rendered = {(edge["from"], edge["to"]): edge for edge in network.get_edges()}
    assert rendered[NODE, CHILD].get("arrows") == "to"  # the containment line wins the pair
    assert rendered[NODE, TARGET].get("dashes") is True


def test_database_rows_are_contained_and_fetched_once(parser):
    subject, fake = parser
    fake.add_page(NODE, blocks=[block(DB, "child_database", {"title": "Books"})])
    fake.add_database(DB, rows=[ROW], title="Books")

    network = subject.parse(NODE)

    assert links(subject) == {(NODE, DB, "contains"), (DB, ROW, "contains")}
    assert [(n.id, n.title, n.kind) for n in subject.nodes if n.id == DB] == [(DB, "Books", "database")]
    assert [n for n in network.nodes if n["id"] == DB][0]["color"] == "#257de0"
    # The row comes from the query result: it is never retrieved a second time.
    assert fake.calls.count(("retrieve", ROW)) == 0


@pytest.mark.parametrize("failing_call", ["page.retrieve", "children", "query"])
def test_rate_limited_requests_are_retried(parser, failing_call):
    subject, fake = parser
    fake.add_page(NODE, blocks=[
        block(CHILD, "child_page", {"title": "Child"}),
        block(DB, "child_database", {"title": "Books"}),
    ])
    fake.add_page(CHILD)
    fake.add_database(DB)
    key = (failing_call, {"page.retrieve": CHILD, "children": NODE, "query": DB}[failing_call])
    fake.failures[key] = [api_error(APIErrorCode.RateLimited, 429, {"Retry-After": "0"}),
                          api_error(APIErrorCode.ServiceUnavailable, 503)]

    subject.parse(NODE)

    assert fake.calls.count(key) == 3  # two attempts that failed, then one that worked


def test_request_still_failing_after_retries_is_raised(parser):
    subject, fake = parser
    fake.add_page(NODE)
    fake.failures[("page.retrieve", NODE)] = api_error(APIErrorCode.RateLimited, 429)

    with pytest.raises(APIResponseError):
        subject.parse(NODE)


def test_unreadable_items_are_skipped_and_reported(parser, capsys):
    subject, fake = parser
    fake.add_page(NODE, blocks=[
        paragraph("p1", mention("secret1"), mention("secret1")),
        block(CHILD, "child_page", {"title": "Child"}),
    ])
    fake.add_page(CHILD)
    for secret in ("secret1", "secret2"):
        fake.add_page(secret)
        fake.failures[("page.retrieve", secret)] = api_error()
    fake.failures[("children", CHILD)] = api_error()

    network = subject.parse(NODE)

    assert ids(network) == {NODE, CHILD}
    assert [error.resource for error in subject.errors] == ["page secret1", "children of block child"]
    assert "Warning: 2 item(s) were skipped" in capsys.readouterr().err


def test_root_that_is_not_a_page_raises(parser):
    subject, fake = parser
    fake.loose_blocks["paragraph"] = paragraph("p1", mention(TARGET))

    with pytest.raises(GraphParseError, match="Unsupported root block type 'paragraph'"):
        subject.parse("paragraph")
    with pytest.raises(GraphParseError, match="Could not read the root 'missing'"):
        subject.parse("missing")


def test_blocks_beyond_the_first_page_are_parsed(parser):
    subject, fake = parser
    blocks = [paragraph(f"p{i}") for i in range(150)]
    blocks[-1] = paragraph("p149", mention(TARGET))
    fake.add_page(NODE, blocks=blocks)
    fake.add_page(TARGET)

    subject.parse(NODE)

    assert links(subject) == {(NODE, TARGET, "reference")}
    assert len(fake.calls) == 5  # root block, root page, two pages of blocks, the target


def test_rows_beyond_the_first_page_are_parsed(parser):
    subject, fake = parser
    rows = [f"row{i}" for i in range(101)]
    fake.add_database(DB, rows=rows)

    subject.parse(DB)

    assert links(subject) == {(DB, row, "contains") for row in rows}


def test_every_page_property_is_read_whatever_its_order(parser):
    subject, fake = parser
    properties = {
        "Name": {"id": "title", "type": "title", "title": [rich("A "), rich("B")]},
        "Tags": {"id": "abc", "type": "multi_select", "multi_select": []},
        "Notes": {"id": "def", "type": "rich_text", "rich_text": [mention(CHILD)]},
        "Rel": {"id": "ghi", "type": "relation", "relation": [{"id": TARGET}]},
    }
    fake.add_page(CHILD)
    fake.add_page(TARGET)
    fake.add_database(DB, rows=[ROW])
    fake.store_pages[ROW] = page(ROW, parent=("database_id", DB), properties=properties)

    subject.parse(DB)

    assert links(subject) == {(DB, ROW, "contains"), (ROW, CHILD, "reference"), (ROW, TARGET, "reference")}
    assert {n.id: n.title for n in subject.nodes}[ROW] == "A B"


def test_untitled_pages_are_named_untitled(parser):
    subject, fake = parser
    fake.add_database(DB, rows=[ROW])
    fake.store_pages[ROW] = page(ROW, parent=("database_id", DB),
                                 properties={"Whatever": {"id": "title", "type": "title", "title": []}})
    fake.store_databases[DB]["title"] = []

    network = subject.parse(DB)

    assert {n.id: n.title for n in subject.nodes} == {DB: "Untitled", ROW: "Untitled"}
    assert {n["label"] for n in network.nodes} == {"Untitled"}


def test_archived_pages_and_databases_are_left_out(parser):
    subject, fake = parser
    fake.add_page(NODE, blocks=[
        block(CHILD, "child_page", {"title": "Child"}),
        block(DB, "child_database", {"title": "Books"}),
        paragraph("p1", mention("old1")),
        block("l1", "link_to_page", {"type": "page_id", "page_id": "old2"}),
    ])
    fake.add_page(CHILD, archived=True)
    fake.add_database(DB, rows=["oldrow"], archived=True)
    fake.add_page("old1", archived=True)
    fake.add_page("old2", archived=True)

    subject.parse(NODE)

    assert ids(subject._graph) == {NODE}
    assert subject.edges == ()


def test_pages_are_fetched_once_per_parse(parser):
    subject, fake = parser
    fake.add_page(NODE, blocks=[paragraph("p1", mention(TARGET)), paragraph("p2", mention(TARGET)),
                                block(CHILD, "child_page", {"title": "Child"})])
    fake.add_page(CHILD, blocks=[paragraph("p3", mention(TARGET))])
    fake.add_page(TARGET)

    subject.parse(NODE)

    assert [fake.calls.count(("page.retrieve", name)) for name in (TARGET, CHILD, NODE)] == [1, 1, 1]


def test_each_parse_starts_from_an_empty_graph(parser):
    subject, fake = parser
    fake.add_page(NODE, blocks=[block(CHILD, "child_page", {"title": "Child"})])
    fake.add_page(CHILD)

    first = subject.parse(NODE)
    second = subject.parse(NODE)

    assert len(second.get_edges()) == 1 and len(second.get_nodes()) == 2
    assert first.get_nodes() == second.get_nodes()
    assert fake.calls.count(("page.retrieve", NODE)) == 2


def test_root_id_may_contain_dashes(parser):
    subject, fake = parser
    fake.add_page("856391c93ae64bd1b7ebf699ca0cd861", blocks=[paragraph("p1", mention(TARGET))])
    fake.add_page(TARGET)

    subject.parse("856391c9-3ae6-4bd1-b7eb-f699ca0cd861")

    assert len(subject.nodes) == 2


def test_export_leaves_the_parsed_network_untouched(parser, tmp_path):
    subject, fake = parser
    fake.add_page(NODE, blocks=[paragraph("p1", rich("a <b> & c"))])

    with pytest.raises(RuntimeError, match="call parse()"):
        subject.export_to_html(str(tmp_path / "empty.html"))

    network = subject.parse(NODE)
    before = network.options.to_json()
    out = tmp_path / "graph.html"
    subject.export_to_html(str(out))

    assert network.options.to_json() == before
    assert network.get_edges() == []
    exported = out.read_text(encoding="utf-8")
    assert "open page" in exported


def test_labels_and_links_are_escaped(parser):
    subject, fake = parser
    fake.add_page(NODE, title='<img src=x onerror="alert(1)">', url='https://notion.so/x"><script>a</script>')

    network = subject.parse(NODE)

    node = network.nodes[0]
    assert node["label"] == "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;"
    assert node["title"] == '<a href="https://notion.so/x&quot;&gt;&lt;script&gt;a&lt;/script&gt;">open page</a>'
    assert "<img src=x" not in network.generate_html() and "<script>a" not in network.generate_html()
