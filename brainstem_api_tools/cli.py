"""Command-line interface for BrainSTEM API tools.

Usage examples
--------------
  brainstem login
  brainstem login --headless
  brainstem login --url http://127.0.0.1:8000/
  brainstem logout
  brainstem load session
  brainstem load session --portal public --filters name.icontains=rat --sort -name
  brainstem load session --id <uuid>
  brainstem load session --limit 20 --offset 40
  brainstem load session --per-page 20 --page 3
  brainstem load session --all
  brainstem save session --data '{"name":"New","projects":["<uuid>"]}'
  brainstem save session --id <uuid> --data '{"description":"updated"}'
  brainstem delete session --id <uuid>
  brainstem import models
  brainstem import fields sessions
  brainstem import validate sessions sessions.csv
  brainstem import run sessions sessions.csv --yes
"""

import argparse
import json
import os
import sys

import requests

from . import batch_import
from .batch_import import BatchImportError
from .brainstem_api_client import (
    AuthenticationError, BrainstemClient, _MODEL_TO_APP, _TOKEN_FILE,
)


def _common_flags(suppress_defaults: bool = False) -> argparse.ArgumentParser:
    """Shared flags available before and after the subcommand.

    The subcommand copies use ``argparse.SUPPRESS`` defaults so they do not
    overwrite a flag given before the subcommand (``brainstem --url X load``).
    """
    def default(value):
        return argparse.SUPPRESS if suppress_defaults else value

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--token",
        default=default(os.environ.get("BRAINSTEM_API_TOKEN")),
        help="API token. Defaults to $BRAINSTEM_API_TOKEN or the cached token.",
    )
    common.add_argument(
        "--headless",
        action="store_true",
        default=default(False),
        help="Print verification URL + code instead of opening a browser.",
    )
    common.add_argument(
        "--url",
        default=default(os.environ.get("BRAINSTEM_API_URL")),
        help="Base URL of the BrainSTEM server. Defaults to $BRAINSTEM_API_URL "
             "or https://www.brainstem.org/.",
    )
    return common


def _build_parser() -> argparse.ArgumentParser:
    common = _common_flags(suppress_defaults=True)

    parser = argparse.ArgumentParser(
        prog="brainstem",
        description="BrainSTEM command-line API client.",
        parents=[_common_flags()],
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # ---- login ------------------------------------------------------
    sub.add_parser(
        "login",
        parents=[common],
        help="Authenticate and cache your API token.",
    )

    # ---- logout -----------------------------------------------------
    sub.add_parser(
        "logout",
        parents=[common],
        help="Remove the cached API token.",
    )

    # ---- load -------------------------------------------------------
    p_load = sub.add_parser("load", parents=[common], help="Load records from BrainSTEM.")
    p_load.add_argument("model", choices=sorted(_MODEL_TO_APP), help="Model name.")
    p_load.add_argument("--portal", default="private", help="'private' or 'public'.")
    p_load.add_argument("--id", help="UUID of a specific record.")
    p_load.add_argument(
        "--filters",
        nargs="+",
        metavar="FIELD=VALUE",
        help="Filter expressions, e.g. name.icontains=rat",
    )
    p_load.add_argument(
        "--sort",
        nargs="+",
        metavar="FIELD",
        help="Sort fields. Prefix with '-' for descending.",
    )
    p_load.add_argument(
        "--include",
        nargs="+",
        metavar="RELATION",
        help="Related models to embed.",
    )
    p_load.add_argument("--limit", type=int,
                        help="Records per page (sent as per_page; default 100).")
    p_load.add_argument("--offset", type=int,
                        help="Records to skip; must be a multiple of the page size.")
    p_load.add_argument("--per-page", type=int, help="Records per page (default 100).")
    p_load.add_argument("--page", type=int, help="Page number, starting at 1.")
    p_load.add_argument(
        "--all",
        action="store_true",
        help="Follow pagination and print all records merged into one JSON object.",
    )

    # ---- save -------------------------------------------------------
    p_save = sub.add_parser("save", parents=[common], help="Create or update a record.")
    p_save.add_argument("model", choices=sorted(_MODEL_TO_APP), help="Model name.")
    p_save.add_argument("--portal", default="private")
    p_save.add_argument("--id", help="UUID of the record to update (omit to create).")
    p_save.add_argument(
        "--data",
        required=True,
        help="JSON string of fields to submit, e.g. '{\"name\":\"x\"}'.",
    )

    # ---- delete -----------------------------------------------------
    p_delete = sub.add_parser("delete", parents=[common], help="Delete a record by ID.")
    p_delete.add_argument("model", choices=sorted(_MODEL_TO_APP), help="Model name.")
    p_delete.add_argument("--portal", default="private")
    p_delete.add_argument("--id", required=True, help="UUID of the record to delete.")

    # ---- reference --------------------------------------------------
    p_reference = sub.add_parser(
        "reference", parents=[common],
        help="Print a page of the server's agent reference (API and data model description).",
    )
    p_reference.add_argument(
        "page", nargs="?", default="index.md",
        help="Page path, e.g. rules.md, resources/session.md, guides/query-planning.md (default: index.md).",
    )

    # ---- import ----------------------------------------------------
    p_import = sub.add_parser(
        "import", parents=[common],
        help="Create many records from a CSV or JSON Lines file (batch import).",
        description="Batch import. The server's reference page batch-import.md (brainstem reference "
                    "batch-import.md) describes the models, columns and row outcomes.",
    )
    actions = p_import.add_subparsers(dest="import_command", required=True)
    actions.add_parser("models", parents=[common], help="List the import models and their required columns.")
    p_fields = actions.add_parser("fields", parents=[common], help="Print the columns of one import model.")
    p_fields.add_argument("model", help="Import model, e.g. sessions.")
    p_lookup = actions.add_parser(
        "lookup", parents=[common], help="List the names a lookup column accepts.")
    p_lookup.add_argument("field", help="Column name, e.g. subject__strain.")
    p_lookup.add_argument("--q", default="", help="Text the name should contain.")
    p_lookup.add_argument(
        "--context", nargs="+", metavar="KEY=VALUE", default=[],
        help="Values of the columns this one depends on, e.g. species='Mus musculus'.")
    p_validate = actions.add_parser(
        "validate", parents=[common], help="Check a file against the import rules; writes nothing.")
    p_run = actions.add_parser(
        "run", parents=[common],
        help="Validate a file, then create its records in small requests. Run it again to continue "
             "an interrupted import.")
    for sub_parser in (p_validate, p_run):
        sub_parser.add_argument("model", help="Import model, e.g. sessions.")
        sub_parser.add_argument(
            "file", help="CSV (header = column names, optional row_id column) or JSON Lines file.")
    p_validate.add_argument("--detail", action="store_true",
                            help="Include normalized values and resolved record ids per row.")
    p_run.add_argument("--state", help="State file recording every row's outcome "
                                       "(default: <file>.<model>.import-state.jsonl).")
    p_run.add_argument("--chunk-size", type=int, default=batch_import.DEFAULT_CHUNK_SIZE,
                       help=f"Rows per request (default {batch_import.DEFAULT_CHUNK_SIZE}).")
    p_run.add_argument("--yes", action="store_true",
                       help="Write without asking for confirmation.")

    return parser


def _progress(message):
    print(message, file=sys.stderr)


def _print_json(value):
    print(json.dumps(value, indent=2, ensure_ascii=False))


def _import_command(client, args, parser):
    """Run ``brainstem import ...``; returns the process exit code."""
    action = args.import_command
    if action == "models":
        _print_json(client.import_definitions())
        return 0
    if action == "fields":
        _print_json(client.import_definitions(args.model))
        return 0
    if action == "lookup":
        context = {}
        for expr in args.context:
            if "=" not in expr:
                parser.error(f"Invalid context '{expr}': expected KEY=VALUE")
            key, value = expr.split("=", 1)
            context[key] = value
        _print_json(client.import_lookup(args.field, args.q, **context))
        return 0

    rows = batch_import.read_rows(args.file)
    if not rows:
        print(f"Error: {args.file} holds no rows.", file=sys.stderr)
        return 1
    if action == "validate":
        result = client.import_validate(args.model, rows, detail=args.detail, progress=_progress)
        _print_json(result)
        return 0 if result["valid"] else 2

    # run: only rows the state file does not already hold as settled are validated and sent
    state_path = args.state or f"{args.file}.{args.model}.import-state.jsonl"
    previous, todo = batch_import.preview(rows, state_path, client._base_url, args.model)
    if previous and client.import_definitions().get("account_id") != previous.account:
        raise BatchImportError("This state file belongs to another account. Check the original import.")
    if not todo:
        report = batch_import.report(previous, rows)
        _print_json(report)
        return 0 if report["complete"] else 1
    result = client.import_validate(args.model, todo, progress=_progress)
    if not result["valid"]:
        _print_json({"valid": False, "summary": result["summary"], "blocked": result["blocked"]})
        print(f"Error: {len(result['blocked'])} rows are blocked; nothing was written.", file=sys.stderr)
        return 2
    summary = ", ".join(f"{count} {name}" for name, count in result["summary"].items() if count)
    print(f"{len(todo)} rows to import into '{args.model}' on {client._base_url} ({summary}).",
          file=sys.stderr)
    if not args.yes:
        if not sys.stdin.isatty():
            print("Error: pass --yes to write without a prompt.", file=sys.stderr)
            return 1
        if input("Write these records? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing was written.", file=sys.stderr)
            return 1
    if previous and not os.path.exists(state_path):
        raise BatchImportError("The state file disappeared during validation. Restore it before continuing.")
    report = client.import_rows(args.model, rows, state_path, chunk_size=args.chunk_size, progress=_progress,
                                import_id=previous.import_id if previous else None)
    _print_json(report)
    return 0 if report["complete"] else 1


def main():
    parser = _build_parser()
    args = parser.parse_args()

    if args.command == "logout":
        if _TOKEN_FILE.exists():
            _TOKEN_FILE.unlink()
            print(f"Logged out. Token removed from {_TOKEN_FILE}")
        else:
            print("No cached token found.")
        return

    if args.command == "reference":
        # The reference is public: never start a login for it.
        client = BrainstemClient(anonymous=True, url=getattr(args, "url", None))
        try:
            print(client.agent_reference(args.page))
        except (ValueError, requests.HTTPError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    client = BrainstemClient(
        token=args.token,
        headless=getattr(args, "headless", False),
        url=getattr(args, "url", None),
    )

    if args.command == "login":
        if args.token:
            print("Logged in with the token from --token / $BRAINSTEM_API_TOKEN "
                  "(not cached).")
        else:
            print(f"Logged in. Token cached at {_TOKEN_FILE}")
        return

    if args.command == "import":
        try:
            code = _import_command(client, args, parser)
        except (ValueError, OSError, AuthenticationError, BatchImportError, requests.RequestException) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            validation = getattr(exc, "validation", None)
            if validation:
                blocked = [row for row in validation.get("rows", []) if row.get("action") == "blocked"]
                _print_json({"valid": False, "blocked": blocked})
            code = 1
        sys.exit(code)

    if args.command == "load":
        filters = {}
        for expr in (args.filters or []):
            if "=" not in expr:
                parser.error(f"Invalid filter '{expr}': expected FIELD=VALUE")
            k, v = expr.split("=", 1)
            filters[k] = v

        limit, offset = args.limit, args.offset
        if args.per_page is not None or args.page is not None:
            if limit is not None or offset is not None:
                parser.error("Use either --per-page/--page or --limit/--offset, not both.")
            if (args.per_page is not None and args.per_page < 1) or \
                    (args.page is not None and args.page < 1):
                parser.error("--per-page and --page must be at least 1.")
            limit = args.per_page
            if args.page is not None:
                offset = (args.page - 1) * (args.per_page or 100)

        load_kwargs = dict(
            portal=args.portal,
            id=args.id,
            filters=filters or None,
            sort=args.sort,
            include=args.include,
            limit=limit,
            offset=offset,
        )
        if args.all:
            try:
                result = client.load(args.model, load_all=True, **load_kwargs)
            except (ValueError, AuthenticationError, requests.HTTPError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)
            print(json.dumps(result, indent=2))
            return

        try:
            resp = client.load(args.model, **load_kwargs)
        except ValueError as exc:
            parser.error(str(exc))

    elif args.command == "save":
        try:
            data = json.loads(args.data)
        except json.JSONDecodeError as exc:
            parser.error(f"Invalid JSON for --data: {exc}")

        resp = client.save(args.model, portal=args.portal, id=args.id, data=data)

    elif args.command == "delete":
        resp = client.delete(args.model, portal=args.portal, id=args.id)

    # Output
    if resp.status_code == 204:
        print("Deleted successfully.")
    else:
        try:
            print(json.dumps(resp.json(), indent=2))
        except Exception:
            print(resp.text)

    if not resp.ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
