import argparse
import sys

from . import NOTION_VERSION, GraphParseError
from .parser import Parser


def main():
    arg_parser = argparse.ArgumentParser(prog="notion-graph")

    arg_parser.add_argument('--page', '-p', help='Notion page ID', required=True)
    arg_parser.add_argument(
        '--token', '-t', help='Notion integration token', required=True)
    arg_parser.add_argument(
        '--out', '-o', help='Output path, e.g. `./graph_out.html`', required=False, default="./graph_out.html")
    args = arg_parser.parse_args()
    parser = Parser(NOTION_VERSION, args.token)
    try:
        parser.parse(args.page)
    except GraphParseError as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
    parser.export_to_html(args.out)


if __name__ == '__main__':
    main()
