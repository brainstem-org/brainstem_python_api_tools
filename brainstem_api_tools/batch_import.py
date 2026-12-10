"""Batch import: validate and write many rows through the server's import endpoints.

The server takes a few rows per request (``/api/private/import/``, described on its reference page
``batch-import.md``). This module turns a table of any length into those requests: it splits the rows,
waits out rate limits, retries lost requests, and keeps the outcome of every row in a state file, so
an interrupted import continues where it stopped and no row is written twice.

Use it through ``BrainstemClient.import_validate`` / ``import_rows`` or the ``brainstem import`` command.
"""

import csv
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests


class BatchImportError(Exception):
    """An import request was refused, or the import cannot continue.

    ``validation`` holds the server's validation result when rows were blocked, and ``response``
    the decoded error body when there was one.
    """

    def __init__(self, message, validation=None, response=None):
        super().__init__(message)
        self.validation = validation
        self.response = response


#: Seconds allowed for one import request; the server ends a request at about 30 seconds.
REQUEST_TIMEOUT = 90
#: Rows per run request unless the caller says otherwise; the server's own limit is higher.
DEFAULT_CHUNK_SIZE = 20
#: Attempts for a request that got no answer (connection lost, timeout, 5xx). Repeating a run
#: request is safe: the server answers rows it has already written with their first outcome.
MAX_ATTEMPTS = 5
#: Longest single wait the runner accepts from a 429 before giving up, in seconds.
MAX_RATE_LIMIT_WAIT = 900

#: Row statuses that are final for an import: the row is never sent again.
DONE = ("created", "unchanged", "skipped_existing", "partial")
#: Statuses under which a row is not sent again. 'unknown' is the server's answer for good under an
#: import_id: sending the row again changes nothing, so it is left for a person.
SETTLED = DONE + ("unknown",)
#: Statuses that need a person before the import is complete.
NEEDS_ATTENTION = ("failed", "partial", "unknown")


# ---------------------------------------------------------------------------
# rows
# ---------------------------------------------------------------------------

def normalize_rows(rows):
    """Return ``[{"row_id", "values"}]`` from rows given in that shape or as plain value dicts.

    A plain dict gets the id ``row-<position>``, counted from 1, so keep the order of the source
    stable between a validation, a run and any later continuation of that run.
    """
    normalized, seen = [], set()
    for position, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ValueError(f"Row {position} is not a dict.")
        if set(row) == {"row_id", "values"} and isinstance(row["values"], dict):
            row_id, values = str(row["row_id"]).strip(), row["values"]
        else:
            row_id, values = f"row-{position}", row
        if not row_id:
            raise ValueError(f"Row {position} has an empty row_id.")
        if row_id in seen:
            raise ValueError(f"Duplicate row_id '{row_id}': every row needs its own.")
        seen.add(row_id)
        normalized.append({"row_id": row_id, "values": values})
    return normalized


def read_rows(path):
    """Read import rows from a CSV file (``.csv``) or a JSON Lines file (``.jsonl``, ``.ndjson``).

    CSV: the header holds the model's column names; an optional ``row_id`` column names the rows,
    otherwise a row is ``row-<line number>`` of the file. Empty cells are left out.
    JSON Lines: one object per line, either the values or ``{"row_id": ..., "values": {...}}``;
    a row without an id is ``row-<line number>``.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    rows = []
    if suffix == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            for record in reader:
                values = {
                    key.strip(): value.strip()
                    for key, value in record.items()
                    if key is not None and value is not None and value.strip()
                }
                row_id = values.pop("row_id", None) or f"row-{reader.line_num}"
                if values:
                    rows.append({"row_id": row_id, "values": values})
    elif suffix in (".jsonl", ".ndjson"):
        with path.open(encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{path}:{line_number}: not valid JSON ({exc.msg}).") from exc
                if not isinstance(record, dict):
                    raise ValueError(f"{path}:{line_number}: expected a JSON object.")
                if set(record) == {"row_id", "values"}:
                    rows.append(record)
                else:
                    rows.append({"row_id": f"row-{line_number}", "values": record})
    else:
        raise ValueError(f"Unsupported file type '{path.suffix}': use .csv, .jsonl or .ndjson.")
    return normalize_rows(rows)


def _chunks(rows, size):
    for start in range(0, len(rows), size):
        yield rows[start:start + size]


# ---------------------------------------------------------------------------
# state file
# ---------------------------------------------------------------------------

class ImportState:
    """The record of one import: its ``import_id`` and the latest outcome of every row.

    A JSON Lines file. The first line identifies the import (server, model, ``import_id``); every
    further line is one row outcome, appended and flushed to disk as soon as the server reports it.
    Reading the file again gives the state of the import, whatever interrupted it.
    """

    def __init__(self, path, server, import_model, import_id=None):
        self.path = Path(path)
        self.import_model = import_model
        self.outcomes = {}
        if self.path.exists() and self.path.stat().st_size:
            self._load(server, import_model, import_id)
        else:
            self.import_id = import_id or f"imp-{uuid.uuid4().hex}"
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._append({
                "type": "import", "import_id": self.import_id, "import_model": import_model,
                "server": server, "started": _now(),
            })

    def _load(self, server, import_model, import_id):
        with self.path.open(encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle if line.strip()]
        header = lines[0] if lines and lines[0].get("type") == "import" else None
        if header is None:
            raise BatchImportError(f"{self.path} is not an import state file.")
        for key, value in (("server", server), ("import_model", import_model)):
            if header.get(key) != value:
                raise BatchImportError(
                    f"{self.path} belongs to another import ({key} '{header.get(key)}', not '{value}'). "
                    "Use one state file per source file, import model and server."
                )
        if import_id and import_id != header["import_id"]:
            raise BatchImportError(f"{self.path} belongs to import_id '{header['import_id']}'.")
        self.import_id = header["import_id"]
        for line in lines[1:]:
            if line.get("type") == "row":
                self.outcomes[line["row_id"]] = line

    def _append(self, *entries):
        with self.path.open("a", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def record(self, outcomes):
        entries = [{"type": "row", **outcome, "at": _now()} for outcome in outcomes]
        self._append(*entries)
        for entry in entries:
            self.outcomes[entry["row_id"]] = entry

    def status(self, row_id):
        return self.outcomes.get(row_id, {}).get("status")


def pending_rows(rows, state_file, server, import_model):
    """The rows an import still has to send, read from its state file without creating one."""
    path = Path(state_file)
    if not (path.exists() and path.stat().st_size):
        return list(rows)
    state = ImportState(path, server, import_model)
    return [row for row in rows if state.status(row["row_id"]) not in SETTLED]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# requests
# ---------------------------------------------------------------------------

def _error_message(body, fallback):
    if isinstance(body, dict):
        return body.get("error") or body.get("detail") or fallback
    return fallback


def _check(resp, endpoint):
    """Decode an answered request: the body for 200 and 400, an exception for everything else."""
    # Imported here: brainstem_api_client imports this module.
    from .brainstem_api_client import AuthenticationError

    try:
        body = resp.json()
    except ValueError:
        body = None
    if resp.status_code == 401:
        raise AuthenticationError(
            "API token is invalid or expired. Run `brainstem login` to re-authenticate."
        )
    if resp.status_code == 403:
        raise BatchImportError(_error_message(body, "This token may not use the import endpoints."), response=body)
    if resp.status_code == 404:
        raise BatchImportError("This BrainSTEM server does not offer batch import.")
    if resp.status_code not in (200, 400) or not isinstance(body, dict):
        raise BatchImportError(f"Unexpected answer from {endpoint}: HTTP {resp.status_code}.", response=body)
    return body


def _get(client, endpoint, params):
    resp = client._session.get(client._address + "private/import/" + endpoint, params=params,
                               timeout=client.DEFAULT_TIMEOUT)
    body = _check(resp, endpoint)
    if resp.status_code == 400:
        raise ValueError(_error_message(body, "The request was refused."))
    return body


def _post(client, endpoint, payload, sleep=time.sleep, notify=None):
    """POST to an import endpoint, waiting out rate limits and retrying requests that got no answer.

    Returns ``(status_code, body)`` for 200 and 400; raises for everything else.
    """
    url = client._address + "private/import/" + endpoint
    failures = 0
    while True:
        try:
            resp = client._session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
        except (requests.ConnectionError, requests.Timeout) as exc:
            problem = f"no answer ({exc.__class__.__name__})"
        else:
            problem = f"HTTP {resp.status_code}" if resp.status_code >= 500 else None

        if problem:
            failures += 1
            if failures >= MAX_ATTEMPTS:
                raise BatchImportError(
                    f"The server did not answer {endpoint} after {failures} attempts ({problem}). "
                    "Nothing is lost: run the same import again to continue."
                )
            if notify:
                notify(f"{problem}; trying again ({failures}/{MAX_ATTEMPTS - 1})")
            sleep(min(2 ** failures, 30))
            continue

        if resp.status_code == 429:
            wait = float(resp.headers.get("Retry-After") or 5)
            if wait > MAX_RATE_LIMIT_WAIT:
                raise BatchImportError(f"Rate limited for {wait:.0f} seconds; continue the import later.")
            if notify:
                notify(f"rate limited; waiting {wait:.0f} s")
            sleep(wait + 1)
            continue

        return resp.status_code, _check(resp, endpoint)


def definitions(client, model=None):
    """The server's import models, or with *model* its columns; limits and row statuses either way."""
    return _get(client, "definitions/", {"model": model} if model else None)


def lookup(client, field, q="", **context):
    """Names the lookup column *field* accepts, among records the account may use."""
    params = {"field": field, "q": q, **{key: value for key, value in context.items() if value}}
    return _get(client, "lookup/", params)["results"]


def validate(client, model, rows, detail=False, chunk_size=None, progress=None, sleep=time.sleep):
    """Validate every row without writing; returns the merged result of all requests.

    ``{"valid", "import_model", "summary", "rows", "blocked"}``: ``rows`` has one entry per row
    (``row_id``, ``action``, ``messages``) and ``blocked`` repeats the ones a run would refuse.
    """
    rows = normalize_rows(rows)
    if chunk_size is None:
        chunk_size = definitions(client)["limits"]["validate_rows"]
    merged = {"valid": True, "import_model": model, "summary": {}, "rows": [], "blocked": []}
    for chunk in _chunks(rows, chunk_size):
        payload = {"import_model": model, "rows": chunk, "detail": bool(detail)}
        status, body = _post(client, "validate/", payload, sleep=sleep, notify=progress)
        if status == 400:
            raise BatchImportError(_error_message(body, "The validation request was refused."), response=body)
        merged["valid"] = merged["valid"] and body["valid"]
        for key, count in body["summary"].items():
            merged["summary"][key] = merged["summary"].get(key, 0) + count
        merged["rows"].extend(body["rows"])
        if progress:
            progress(f"validated {len(merged['rows'])}/{len(rows)} rows")
    merged["blocked"] = [row for row in merged["rows"] if row["action"] == "blocked"]
    return merged


def run(client, model, rows, state_file, chunk_size=DEFAULT_CHUNK_SIZE, import_id=None, progress=None,
        sleep=time.sleep):
    """Write *rows* in small requests, keeping every outcome in *state_file*; returns a report.

    Rows the state file already holds as written are skipped, so running the same call again
    continues an interrupted import. Rows that failed are sent again (correct them first); rows
    the server reports as ``partial`` or ``unknown`` are left for a person, see the report.

    Raises ``BatchImportError`` when the server refuses a request because rows are blocked
    (``.validation`` says which); nothing of that request is written, and everything written
    before it is in the state file.
    """
    rows = normalize_rows(rows)
    if chunk_size < 1:
        raise ValueError("chunk_size must be at least 1.")
    state = ImportState(state_file, client._base_url, model, import_id)
    pending = [row for row in rows if state.status(row["row_id"]) not in SETTLED]
    skipped = len(rows) - len(pending)
    if progress and skipped:
        progress(f"{skipped} rows already settled in {state.path}; {len(pending)} to send")

    stalled = 0
    while pending:
        chunk, pending = pending[:chunk_size], pending[chunk_size:]
        payload = {"import_model": model, "import_id": state.import_id, "rows": chunk}
        status, body = _post(client, "run/", payload, sleep=sleep, notify=progress)
        if status == 400:
            raise BatchImportError(
                _error_message(body, "The server refused the request.") + f" State file: {state.path}",
                validation=body.get("validation"), response=body,
            )
        state.record(body["rows"])
        again = {row["row_id"] for row in body["rows"] if row["status"] == "not_processed"}
        stalled = stalled + 1 if len(again) == len(chunk) else 0
        if stalled >= 3:
            raise BatchImportError(
                "The server processed no row in three requests; continue the import later. "
                f"State file: {state.path}"
            )
        pending = [row for row in chunk if row["row_id"] in again] + pending
        if progress:
            progress(f"{len(rows) - len(pending)}/{len(rows)} rows settled")

    return report(state, rows)


def report(state, rows):
    """Summary of an import from its state: counts per status and the rows that need attention."""
    summary, attention = {}, []
    for row in rows:
        outcome = state.outcomes.get(row["row_id"])
        status = outcome["status"] if outcome else "pending"
        summary[status] = summary.get(status, 0) + 1
        if status in NEEDS_ATTENTION:
            attention.append({key: outcome[key] for key in ("row_id", "status", "error", "records") if key in outcome})
    return {
        "import_model": state.import_model,
        "import_id": state.import_id,
        "state_file": str(state.path),
        "total": len(rows),
        "summary": summary,
        "complete": not attention and "pending" not in summary,
        "needs_attention": attention,
    }
