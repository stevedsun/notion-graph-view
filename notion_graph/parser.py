'''
Parsing model:

    root block -> page | database
    page       -> node, title property, other properties (relation | rich_text), child blocks
    database   -> node, pages
    block      -> rich_text mentions | table cells | link_to_page target | child_page | child_database
                  | children blocks (column_list -> column, table -> table_row, toggled blocks)

The traversal collects plain ``Node``/``Edge`` records first; the pyvis ``Network`` is
rendered from them, so re-rendering never mutates the result of a previous render.
'''

from __future__ import annotations

import html
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Literal, Optional

from notion_client import APIErrorCode, APIResponseError, Client
from notion_client.errors import HTTPResponseError
from pyvis.network import Network

__all__ = ["Edge", "GraphParseError", "Node", "ParseError", "Parser"]

NodeKind = Literal["page", "database"]
EdgeKind = Literal["contains", "reference"]

PAGE: NodeKind = "page"
DATABASE: NodeKind = "database"

#: ``A contains B`` when B is a child page of A, or a row of database A.
CONTAINS: EdgeKind = "contains"
#: ``A references B`` when A mentions B (in body text, a title or a table cell),
#: links to B, or has a relation property pointing at B.
REFERENCE: EdgeKind = "reference"

COLOR_BG = "#fff"
COLOR_NODE = {"page": "#757575", "database": "#257de0"}
# Shape repeats the page/database distinction without relying on color.
SHAPE_NODE = {"page": "dot", "database": "square"}

NOTION_PAGE_SIZE = 100
MAX_ATTEMPTS = 5
MAX_REPORTED_ERRORS = 10
UNTITLED = "Untitled"

# Handlers for the block types the parser knows how to interpret. Any other block
# type (image, embed, bookmark, ...) is ignored on purpose.
_BLOCK_HANDLERS: dict[str, Callable[..., None]] = {}


def _handles(*block_types: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Register a ``Parser`` method as the handler of one or more block types."""
    def register(handler: Callable[..., None]) -> Callable[..., None]:
        for block_type in block_types:
            _BLOCK_HANDLERS[block_type] = handler
        return handler
    return register


def _normalize_id(object_id: str) -> str:
    """Notion accepts IDs with or without dashes; use the dashed-free form as key everywhere."""
    return object_id.replace("-", "").lower()


def _is_archived(obj: dict) -> bool:
    # ``in_trash`` replaces ``archived`` in Notion API versions later than the pinned one.
    return bool(obj.get("archived", obj.get("in_trash", False)))


def _plain_text(rich_text_list: Optional[list]) -> str:
    """A title or a text is often split into several rich_text items, one per formatting run."""
    return "".join(item.get("plain_text", "") for item in rich_text_list or [])


def _title_property(properties: dict) -> Optional[dict]:
    """The title property of a page. Its id is always ``title``; the name is chosen by the user."""
    for prop in properties.values():
        if prop.get("id") == "title" or prop.get("type") == "title":
            return prop
    return properties.get("title") or properties.get("Name")


def _node(kind: NodeKind, obj: dict) -> Node:
    if kind == DATABASE:
        title = obj["title"] if isinstance(obj.get("title"), str) else _plain_text(obj.get("title"))
    else:
        title_property = _title_property(obj.get("properties", {}))
        title = _plain_text(title_property.get("title")) if title_property else ""
    return Node(id=obj["id"], kind=kind, title=title or UNTITLED, url=obj.get("url", "") or "")


@dataclass(frozen=True)
class Node:
    """A page or a database in the graph."""

    id: str
    kind: NodeKind
    title: str
    url: str


@dataclass(frozen=True)
class Edge:
    """A link between two nodes. ``source`` is the container or the page making the reference."""

    source: str
    target: str
    kind: EdgeKind


@dataclass(frozen=True)
class ParseError:
    """A resource that was skipped because the Notion API refused to return it."""

    resource: str
    message: str

    def __str__(self) -> str:
        return f"{self.resource}: {self.message}"


class GraphParseError(Exception):
    """The graph could not be built at all, e.g. the root page is not accessible."""


class Parser:
    def __init__(self, notion_version: str, bearer_token: str) -> None:
        self._notion = Client(notion_version=notion_version, auth=bearer_token)
        self._reset()

    @property
    def nodes(self) -> tuple:
        """The pages and databases of the last :meth:`parse` call."""
        return tuple(self._nodes.values())

    @property
    def edges(self) -> tuple:
        """The links of the last :meth:`parse` call, each tagged as ``contains`` or ``reference``."""
        return tuple(self._edges.values())

    @property
    def errors(self) -> tuple:
        """Resources skipped during the last :meth:`parse` call."""
        return tuple(self._errors)

    def parse(self, root_id: str) -> Network:
        """Traverse the page or database ``root_id`` and return a fresh pyvis ``Network``.

        Every call starts from an empty graph. Items the API refuses to return are
        skipped and reported on stderr; see :attr:`errors`.
        """
        print('Parsing ...')
        self._reset()
        self._parse_root(_normalize_id(root_id))
        self._graph = self._build_network(physics=False)
        self._report_errors()
        print('Parsing ... done')
        return self._graph

    def export_to_html(self, file_path: str) -> None:
        """Write the last parsed graph to ``file_path`` as a self-contained HTML page."""
        if self._graph is None:
            raise RuntimeError("Nothing to export: call parse() before export_to_html().")
        page = self._build_network(physics=True).generate_html()
        with open(file_path, mode='w', encoding='utf-8') as fp:
            fp.write(page)
        print('Graph is generated at:', file_path)

    # Traversal

    def _parse_root(self, root_id: str) -> None:
        block = self._request(f"block {root_id}", lambda: self._notion.blocks.retrieve(root_id))
        if block is None:
            raise GraphParseError(
                f"Could not read the root '{root_id}'. Check that it is a page or database id "
                f"and that the integration is connected to it. ({self._errors[-1].message})")
        if _is_archived(block):
            raise GraphParseError(f"The root '{root_id}' is archived.")

        if block["type"] == "child_page":
            self._parse_page(block["id"])
        elif block["type"] == "child_database":
            self._parse_database(block["id"])
        else:
            raise GraphParseError(
                f"Unsupported root block type '{block['type']}': the root must be a page or a database.")

    def _parse_page(self, page_id: str, page: Optional[dict] = None, parent_id: Optional[str] = None) -> None:
        key = _normalize_id(page_id)
        if key in self._visited:
            return
        if page is None:
            page = self._fetch_page(key)
        else:
            self._pages.setdefault(key, page)
        if page is None or _is_archived(page):
            return

        self._visited.add(key)
        self._add_node(_node(PAGE, page), parent_id, CONTAINS)
        for prop in page.get("properties", {}).values():
            prop_type = prop.get("type")
            if prop_type == "relation":
                for relation in prop["relation"]:
                    self._add_reference(PAGE, relation["id"], page["id"])
            elif prop_type in ("title", "rich_text"):
                self._parse_rich_text(prop[prop_type], page["id"])
        self._parse_block_children(page["id"], page["id"])

    def _parse_database(self, database_id: str, database: Optional[dict] = None,
                        parent_id: Optional[str] = None) -> None:
        key = _normalize_id(database_id)
        if key in self._visited:
            return
        if database is None:
            database = self._fetch_database(key)
        else:
            self._databases.setdefault(key, database)
        if database is None or _is_archived(database):
            return

        self._visited.add(key)
        self._add_node(_node(DATABASE, database), parent_id, CONTAINS)
        for page in self._paginate(
                f"pages of database {key}",
                lambda **kwargs: self._notion.databases.query(key, **kwargs)):
            self._parse_page(page["id"], page=page, parent_id=database["id"])

    def _parse_block_children(self, block_id: str, page_id: str) -> None:
        for block in self._paginate(
                f"children of block {block_id}",
                lambda **kwargs: self._notion.blocks.children.list(block_id, **kwargs)):
            self._parse_block(block, page_id)

    def _parse_block(self, block: dict, page_id: str) -> None:
        handler = _BLOCK_HANDLERS.get(block["type"])
        if handler is not None and not _is_archived(block):
            handler(self, block, page_id)

    @_handles("child_page")
    def _on_child_page(self, block: dict, page_id: str) -> None:
        self._parse_page(block["id"], parent_id=page_id)

    @_handles("child_database")
    def _on_child_database(self, block: dict, page_id: str) -> None:
        self._parse_database(block["id"], parent_id=page_id)

    @_handles("link_to_page")
    def _on_link_to_page(self, block: dict, page_id: str) -> None:
        # {"type": "page_id", "page_id": "..."} or {"type": "database_id", "database_id": "..."}
        link = block["link_to_page"]
        kind = DATABASE if link["type"] == "database_id" else PAGE
        self._add_reference(kind, link[link["type"]], page_id)

    @_handles("column_list", "column", "table")
    def _on_container_block(self, block: dict, page_id: str) -> None:
        if block.get("has_children", False):
            self._parse_block_children(block["id"], page_id)

    @_handles("paragraph", "bulleted_list_item", "numbered_list_item", "toggle", "to_do", "quote",
              "callout", "heading_1", "heading_2", "heading_3")
    def _on_text_block(self, block: dict, page_id: str) -> None:
        self._parse_rich_text(block[block["type"]].get("rich_text"), page_id)
        # Children of a toggle or of a toggled heading belong to the page, not to the block.
        if block.get("has_children", False) or block.get("is_toggleable", False):
            self._parse_block_children(block["id"], page_id)

    @_handles("table_row")
    def _on_table_row(self, block: dict, page_id: str) -> None:
        for cell in block["table_row"].get("cells", []):
            self._parse_rich_text(cell, page_id)

    def _parse_rich_text(self, rich_text_list: Optional[list], page_id: str) -> None:
        for item in rich_text_list or []:
            if item.get("type") == "mention" and item["mention"].get("type") in ("page", "database"):
                kind: NodeKind = item["mention"]["type"]
                self._add_reference(kind, item["mention"][kind]["id"], page_id)

    def _add_reference(self, kind: NodeKind, target_id: str, page_id: str) -> None:
        # Referenced pages are not traversed: pages under the root are reached through the
        # traversal already, and pages outside it are not readable by this integration.
        obj = self._fetch_page(target_id) if kind == PAGE else self._fetch_database(target_id)
        if obj is not None and not _is_archived(obj):
            self._add_node(_node(kind, obj), page_id, REFERENCE)

    # Graph model

    def _reset(self) -> None:
        self._nodes: dict[str, Node] = {}
        self._edges: dict[tuple, Edge] = {}
        self._graph: Optional[Network] = None
        self._errors: list = []
        self._visited: set = set()
        self._pages: dict = {}
        self._databases: dict = {}

    def _add_node(self, node: Node, source_id: Optional[str], edge_kind: EdgeKind) -> None:
        if node.id not in self._nodes:
            print("+node:", node.title)
            self._nodes[node.id] = node
        if source_id is not None:
            self._add_edge(source_id, node.id, edge_kind)

    def _add_edge(self, source_id: str, target_id: str, kind: EdgeKind) -> None:
        if _normalize_id(source_id) == _normalize_id(target_id):
            return
        self._edges.setdefault((kind, source_id, target_id), Edge(source_id, target_id, kind))

    def _build_network(self, physics: bool) -> Network:
        graph = Network(bgcolor=COLOR_BG, font_color=True, height="750px", cdn_resources="in_line")
        for node in self._nodes.values():
            link = f'<a href="{html.escape(node.url, quote=True)}">open page</a>' if node.url else node.kind
            graph.add_node(
                node.id,
                label=html.escape(node.title),
                title=link,
                color=COLOR_NODE[node.kind],
                shape=SHAPE_NODE[node.kind],
                size=10,
                borderWidth=0)

        # The layout is undirected, so one line is drawn per pair of nodes. Containment is
        # drawn first and wins the line when two nodes are both nested and cross-referenced.
        drawn: set = set()
        for edge in sorted(self._edges.values(), key=lambda e: e.kind != CONTAINS):
            pair = frozenset((edge.source, edge.target))
            if pair in drawn:
                continue
            drawn.add(pair)
            if edge.kind == CONTAINS:
                graph.add_edge(edge.source, edge.target, arrows="to")
            else:
                graph.add_edge(edge.source, edge.target, dashes=True)

        if physics:
            graph.repulsion(node_distance=200, spring_length=200)
        return graph

    # Notion API access

    def _fetch_page(self, page_id: str) -> Optional[dict]:
        return self._cached("page", _normalize_id(page_id), self._pages,
                            lambda: self._notion.pages.retrieve(_normalize_id(page_id)))

    def _fetch_database(self, database_id: str) -> Optional[dict]:
        key = _normalize_id(database_id)
        return self._cached("database", key, self._databases, lambda: self._notion.databases.retrieve(key))

    def _cached(self, resource_type: str, key: str, cache: dict, request: Callable[[], Any]) -> Optional[dict]:
        if key not in cache:
            cache[key] = self._request(f"{resource_type} {key}", request)
        return cache[key]

    def _paginate(self, description: str, request: Callable[..., Any]) -> Iterator[dict]:
        next_cursor = None
        while True:
            data = self._request(
                description, lambda: request(page_size=NOTION_PAGE_SIZE, start_cursor=next_cursor))
            if data is None:
                return
            yield from data["results"]
            if not data.get("has_more") or not data.get("next_cursor"):
                return
            next_cursor = data["next_cursor"]

    def _request(self, description: str, request: Callable[[], Any]) -> Optional[Any]:
        """Call the Notion API.

        Rate limits and server-side failures are retried. Any other API error is recorded in
        :attr:`errors` and the caller receives ``None``, so one unreadable item never hides
        its siblings. A request that still fails after every retry is raised: the graph would
        be silently incomplete.
        """
        for attempt in range(MAX_ATTEMPTS):
            try:
                return request()
            except APIResponseError as error:
                if error.code != APIErrorCode.RateLimited and getattr(error, "status", 0) < 500:
                    self._errors.append(ParseError(description, str(getattr(error, "message", None) or error)))
                    return None
                last_error = error
            except HTTPResponseError as error:
                # A non-JSON response, typically a gateway or proxy failure.
                last_error = error
            if attempt < MAX_ATTEMPTS - 1:
                time.sleep(self._retry_delay(last_error, attempt))
        raise last_error

    @staticmethod
    def _retry_delay(error: Exception, attempt: int) -> float:
        headers = getattr(error, "headers", None)
        retry_after = headers.get("Retry-After") if headers is not None else None
        if retry_after is not None:
            return max(0.0, float(retry_after))
        return min(2 ** attempt, 8)

    def _report_errors(self) -> None:
        if not self._errors:
            return
        print(f"Warning: {len(self._errors)} item(s) were skipped because the Notion API "
              f"returned an error:", file=sys.stderr)
        for error in self._errors[:MAX_REPORTED_ERRORS]:
            print(f"  {error}", file=sys.stderr)
        hidden = len(self._errors) - MAX_REPORTED_ERRORS
        if hidden > 0:
            print(f"  ... and {hidden} more", file=sys.stderr)
