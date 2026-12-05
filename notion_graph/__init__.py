from .parser import GraphParseError, Parser
from pyvis.network import Network

NOTION_VERSION = '2022-06-28'


class NotionGraph:
    """The main class to parse Notion page.

    :param bearer_token: Notion integration token`.
    """

    def __init__(self, bearer_token: str) -> None:
        self._parser = Parser(NOTION_VERSION, bearer_token)

    def parse(self, page_id: str) -> Network:
        """Parse a given Notion page, get the pyvis.network.Network object.

        Each call builds a new graph. Pages the integration cannot read are left out and
        listed in :attr:`errors`; :class:`GraphParseError` is raised when the page itself
        cannot be read.
        """
        return self._parser.parse(page_id)

    @property
    def nodes(self) -> tuple:
        """The pages and databases of the last :meth:`parse` call, as :class:`Node` records."""
        return self._parser.nodes

    @property
    def edges(self) -> tuple:
        """The links of the last :meth:`parse` call, as :class:`Edge` records."""
        return self._parser.edges

    @property
    def errors(self) -> tuple:
        """Items skipped by the last :meth:`parse` call, one :class:`ParseError` each."""
        return self._parser.errors

    def export(self, file_path):
        """Export the graph of the last :meth:`parse` call to a file"""
        return self._parser.export_to_html(file_path)
