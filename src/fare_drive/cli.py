from __future__ import annotations

import argparse

from . import client, server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fare-drive")
    subparsers = parser.add_subparsers(dest="mode", required=True)

    server_parser = subparsers.add_parser("server", help="Server mode commands")
    server.add_parser(server_parser)

    client_parser = subparsers.add_parser("client", help="Client mode commands")
    client.add_parser(client_parser)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
