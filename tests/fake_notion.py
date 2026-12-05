"""An in-memory stand-in for the Notion API used by the parser tests."""

import httpx
from notion_client import APIErrorCode, APIResponseError

PAGE_SIZE = 100


def api_error(code=APIErrorCode.RestrictedResource, status=403, headers=None):
    request = httpx.Request("GET", "https://api.notion.com/v1/pages/x")
    return APIResponseError(httpx.Response(status, request=request, headers=headers or {}), "no access", code)


def rich(text):
    return {"type": "text", "plain_text": text}


def mention(target_id, kind="page"):
    return {"type": "mention", "mention": {"type": kind, kind: {"id": target_id}}}


def block(block_id, block_type, value=None, children=None, **extra):
    return {
        "object": "block", "id": block_id, "type": block_type, "archived": False,
        "has_children": bool(children), block_type: value or {}, **extra,
    } | {"_children": list(children or [])}


def paragraph(block_id, *rich_text):
    return block(block_id, "paragraph", {"rich_text": list(rich_text)})


def page(page_id, title="Untitled", parent=("page_id", "parent"), properties=None, **extra):
    if properties is None:
        properties = {"title": {"id": "title", "type": "title", "title": [rich(title)]}}
    return {
        "object": "page", "id": page_id, "url": f"https://notion.so/{page_id}", "archived": False,
        "parent": {"type": parent[0], parent[0]: parent[1]}, "properties": properties, **extra,
    }


def database(database_id, title="Database", parent=("page_id", "parent"), **extra):
    return {"object": "database", "id": database_id, "url": f"https://notion.so/{database_id}",
            "archived": False, "parent": {"type": parent[0], parent[0]: parent[1]},
            "title": [rich(title)], **extra}


class Endpoint:
    def __init__(self, fake, kind):
        self._fake = fake
        self._kind = kind

    def retrieve(self, object_id):
        fake = self._fake
        return fake.call((f"{self._kind}.retrieve", object_id), lambda: fake.retrieve(self._kind, object_id))

    def list(self, block_id, **kwargs):
        fake = self._fake
        return fake.call(("children", block_id), lambda: fake.children(block_id, kwargs))

    def query(self, database_id, **kwargs):
        fake = self._fake
        return fake.call(("query", database_id), lambda: fake.rows(database_id, kwargs))


class FakeNotion:
    """Pages, databases, block children and per-call failures, with every call logged."""

    def __init__(self):
        self.store_pages = {}
        self.store_databases = {}
        self.block_children = {}
        self.loose_blocks = {}
        self.failures = {}  # call key -> exception, or a list consumed one entry per attempt
        self.calls = []
        self.blocks = Endpoint(self, "block")
        self.blocks.children = Endpoint(self, "block")
        self._pages_api = Endpoint(self, "page")
        self._databases_api = Endpoint(self, "database")

    @property
    def pages(self):
        return self._pages_api

    @property
    def databases(self):
        return self._databases_api

    def call(self, key, respond):
        self.calls.append(key)
        failure = self.failures.get(key)
        if isinstance(failure, list):
            if failure:
                raise failure.pop(0)
        elif failure is not None:
            raise failure
        return respond()

    def retrieve(self, kind, object_id):
        object_id = object_id.replace("-", "")
        if kind == "page" and object_id in self.store_pages:
            return self.store_pages[object_id]
        if kind == "database" and object_id in self.store_databases:
            return self.store_databases[object_id]
        if kind == "block" and object_id in self.loose_blocks:
            return self.loose_blocks[object_id]
        # A page or database id is also the id of the block that represents it.
        if object_id in self.store_pages:
            return block(object_id, "child_page", {"title": ""})
        if object_id in self.store_databases:
            return block(object_id, "child_database", {"title": ""})
        raise api_error(APIErrorCode.ObjectNotFound, status=404)

    def children(self, block_id, kwargs):
        return self._page(self._find(block_id.replace("-", "")), kwargs)

    def rows(self, database_id, kwargs):
        rows = [p for p in self.store_pages.values()
                if p["parent"] == {"type": "database_id", "database_id": database_id}]
        return self._page(rows, kwargs)

    def _find(self, block_id):
        """The children of a block, wherever it is nested in the registered block trees."""
        if block_id in self.block_children:
            return self.block_children[block_id]
        for blocks in self.block_children.values():
            found = self._find_in(blocks, block_id)
            if found is not None:
                return found
        raise KeyError(block_id)

    @classmethod
    def _find_in(cls, blocks, block_id):
        for item in blocks:
            if item["id"] == block_id:
                return item["_children"]
            found = cls._find_in(item["_children"], block_id)
            if found is not None:
                return found
        return None

    def _page(self, items, kwargs):
        start = int(kwargs.get("start_cursor") or 0)
        window = items[start:start + kwargs.get("page_size", PAGE_SIZE)]
        more = start + len(window) < len(items)
        return {"results": window, "has_more": more, "next_cursor": str(start + len(window)) if more else None}

    def add_page(self, page_id, blocks=(), **kwargs):
        self.store_pages[page_id] = page(page_id, **kwargs)
        self.block_children[page_id] = list(blocks)

    def add_database(self, database_id, rows=(), **kwargs):
        self.store_databases[database_id] = database(database_id, **kwargs)
        for row in rows:
            self.store_pages[row] = page(row, parent=("database_id", database_id),
                                  properties={"Name": {"id": "title", "type": "title", "title": [rich(row)]}})
            self.block_children[row] = []
        self.block_children[database_id] = []
