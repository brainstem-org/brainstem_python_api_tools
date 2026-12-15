"""Batch import: validate and write many rows through the server's import endpoints.

The server takes a few rows per request (``/api/private/import/``, described on its reference page
``batch-import.md``). This module turns a table of any length into those requests: it splits the rows,
waits out rate limits, retries lost requests, and keeps the outcome of every row in a state file, so
an interrupted import can continue while the server still holds its receipts.

Use it through ``BrainstemClient.import_validate`` / ``import_rows`` or the ``brainstem import`` command.
"""

import csv
import hashlib
import json
import math
import os
import re
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from filelock import FileLock, Timeout


class BatchImportError(Exception):
    """An import request was refused, or the import cannot continue.

    ``validation`` holds the server's validation result when rows were blocked, and ``response``
    the decoded error body when there was one.
    """

    def __init__(self, message, validation=None, response=None):
        super().__init__(message)
        self.validation = validation
        self.response = response


IMPORT_PATH = "api/private/import/"
TOKEN_INFO = "api/auth/token/info/"
API_SURFACE = "reference/data/api_surface.json"

#: Seconds allowed for one import request; the server ends a request at about 30 seconds.
REQUEST_TIMEOUT = 90
#: Rows per run request unless the caller says otherwise; the server's own limit is higher.
DEFAULT_CHUNK_SIZE = 20
#: Attempts after a lost connection, timeout or 5xx. Replays rely on the server's cached receipts.
MAX_ATTEMPTS = 5
#: Total wait per request the runner accepts from a 429 before giving up, in seconds.
MAX_RATE_LIMIT_WAIT = 900

#: Never resend these rows. Partial and unknown outcomes need reconciliation.
SETTLED = ("created", "unchanged", "skipped_existing", "partial", "unknown")
STATUSES = SETTLED + ("failed", "not_processed")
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
            headers = [name.strip() for name in reader.fieldnames or []]
            if not headers or not all(headers) or len(headers) != len(set(headers)):
                raise ValueError(f"{path}: empty or duplicate CSV column name.")
            for record in reader:
                if None in record or None in record.values():
                    raise ValueError(f"{path}:{reader.line_num}: unexpected number of CSV cells.")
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


def _chunks(rows, size, body_bytes, **base):
    """Match requests' JSON encoding, including escaped Unicode and separators."""
    if size < 1:
        raise ValueError("chunk_size must be at least 1.")
    overhead = len(json.dumps({**base, "rows": []}))
    chunk, used = [], overhead
    for row in rows:
        length = len(json.dumps(row, allow_nan=False))
        if overhead + length > body_bytes:
            raise BatchImportError(f"Row {row['row_id']} exceeds the server's request byte limit.")
        if chunk and (len(chunk) >= size or used + 2 + length > body_bytes):
            yield chunk
            chunk, used = [], overhead
        used += length + (2 if chunk else 0)
        chunk.append(row)
    if chunk:
        yield chunk


def _fingerprints(rows):
    return {
        row["row_id"]: hashlib.sha256(json.dumps(row["values"], sort_keys=True, allow_nan=False).encode()).hexdigest()
        for row in rows
    }


class ImportState:
    """One append-only journal. Persist the exact input identity before sending any writes."""

    def __init__(self, path, server, import_model, import_id=None, *, account=None, rows=None):
        self.path = Path(path)
        self.import_model = import_model
        self.outcomes = {}
        self._header = None
        if self.path.exists():
            try:
                self._load(server, import_model, import_id)
            except (KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
                raise BatchImportError(
                    f"{path} is damaged or is not an import state file. Check it before retrying."
                ) from exc
        else:
            if not account or not rows:
                raise BatchImportError("New imports require an account and source rows.")
            self.import_id = f"imp-{uuid.uuid4().hex}" if import_id is None else import_id
            if not isinstance(self.import_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", self.import_id):
                raise BatchImportError("Invalid import_id. Use 8 to 64 letters, digits, underscores or hyphens.")
            self.started = datetime.now(timezone.utc)
            self.account = account
            self.hashes = _fingerprints(rows)
            # Create the journal with the first attempt, after every pending row fits a run request.
            self._header = {
                "type": "import", "import_id": self.import_id, "import_model": import_model, "account": account,
                "server": server, "started": self.started.isoformat(), "hashes": self.hashes,
            }
        if account is not None and account != self.account:
            raise BatchImportError("This state file belongs to another account. Check the original import.")
        if rows is not None and self._header is None:
            self.check_source(rows)

    def _load(self, server, import_model, import_id):
        with self.path.open(encoding="utf-8") as handle:
            first = handle.readline()
            if not first.endswith("\n"):
                raise ValueError("Incomplete header")
            header = json.loads(first)
            if header.get("type") != "import" or not header.get("import_id"):
                raise BatchImportError(f"{self.path} is not an import state file.")
            if header["server"] != server or header["import_model"] != import_model:
                raise BatchImportError(f"{self.path} belongs to another import. Check the server and model.")
            self.import_id = header["import_id"]
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", self.import_id):
                raise ValueError("Invalid import_id")
            if import_id is not None and import_id != self.import_id:
                raise BatchImportError(f"{self.path} belongs to import_id '{self.import_id}'.")
            self.account = header["account"]
            self.started = datetime.fromisoformat(header["started"])
            self.hashes = header["hashes"]
            if not self.started.tzinfo or not isinstance(self.hashes, dict) or not self.hashes:
                raise ValueError("Invalid state header")
            for line in handle:
                if not line.endswith("\n"):
                    raise ValueError("Interrupted state write")
                entry = json.loads(line)
                if entry["type"] == "attempt":
                    for key, digest in entry["hashes"].items():
                        if key not in self.hashes or self.status(key) in SETTLED:
                            raise ValueError("Invalid attempt")
                        self.hashes[key] = digest
                        self.outcomes.pop(key, None)
                elif entry["type"] == "row" and entry["row_id"] in self.hashes and entry["status"] in STATUSES:
                    if self.status(entry["row_id"]) in SETTLED:
                        raise ValueError("Repeated final outcome")
                    self.outcomes[entry["row_id"]] = entry
                else:
                    raise ValueError("Unexpected state entry")

    def check_source(self, rows):
        hashes = _fingerprints(rows)
        if hashes.keys() != self.hashes.keys():
            raise BatchImportError("Source row identifiers changed. Restore the original input before continuing.")
        for key, digest in hashes.items():
            if digest != self.hashes[key] and self.status(key) not in ("failed", "not_processed"):
                raise BatchImportError(f"Source row {key} changed. Check the original import before continuing.")

    def attempting(self, rows):
        self._append({"type": "attempt", "hashes": _fingerprints(rows)})

    def _append(self, *entries):
        create = self._header is not None
        flags = os.O_WRONLY | (os.O_CREAT | os.O_EXCL if create else os.O_APPEND)
        with os.fdopen(os.open(self.path, flags, 0o600), "a", encoding="utf-8") as handle:
            if create:
                entries = (self._header, *entries)
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self._header = None

    def record(self, outcomes):
        entries = [{"type": "row", **outcome, "at": _now()} for outcome in outcomes]
        self._append(*entries)
        for entry in entries:
            self.outcomes[entry["row_id"]] = entry

    def status(self, row_id):
        return self.outcomes.get(row_id, {}).get("status")


def preview(rows, state_file, server, import_model):
    """The rows an import still has to send, read from its state file without creating one."""
    path = Path(state_file)
    if not path.exists():
        return None, list(rows)
    state = ImportState(path, server, import_model, rows=rows)
    return state, [row for row in rows if state.status(row["row_id"]) not in SETTLED]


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


def _get(client, endpoint, params=None):
    status, body = _request(client, endpoint, params, get=True)
    if status == 400:
        raise ValueError(_error_message(body, "The request was refused."))
    return body


def _request(client, endpoint, payload, sleep=time.sleep, notify=None, get=False, expires=None):
    """Budget transport retries and cumulative rate-limit waits separately."""
    url = client._base_url + endpoint
    failures = waited = 0
    while True:
        if expires and datetime.now(timezone.utc) >= expires:
            raise BatchImportError("Replay window expired. Reconcile this import against BrainSTEM before continuing.")
        try:
            if get:
                # Suppress the session's bearer token on public reference requests.
                headers = {"Authorization": None} if endpoint == API_SURFACE else None
                resp = client._session.get(url, params=payload, headers=headers, timeout=client.DEFAULT_TIMEOUT)
            else:
                resp = client._session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
        except (requests.ConnectionError, requests.Timeout) as exc:
            problem = f"no answer ({exc.__class__.__name__})"
        else:
            problem = f"HTTP {resp.status_code}" if resp.status_code >= 500 else None

        if problem:
            failures += 1
            if failures >= MAX_ATTEMPTS:
                advice = "Try again later."
                if endpoint == IMPORT_PATH + "run/":
                    advice = (
                        "Retry with the same state file. If the replay window has expired or cached receipts "
                        "may have been lost, check the affected records in BrainSTEM first."
                    )
                raise BatchImportError(f"Request to {endpoint} failed after {failures} attempts ({problem}). {advice}")
            if notify:
                notify(f"{problem}; trying again ({failures}/{MAX_ATTEMPTS - 1})")
            sleep(min(2 ** failures, 30))
            continue

        if resp.status_code == 429:
            try:
                wait = float(resp.headers.get("Retry-After") or 5)
            except ValueError as exc:
                raise BatchImportError("Invalid Retry-After header.") from exc
            waited += wait + 1
            if not math.isfinite(wait) or wait < 0 or waited > MAX_RATE_LIMIT_WAIT:
                raise BatchImportError("Rate limited. Continue the import later.")
            if notify:
                notify(f"rate limited; waiting {wait:.0f} s")
            sleep(wait + 1)
            continue

        return resp.status_code, _check(resp, endpoint)


def _limits(client):
    """Read the public batch limits before sizing requests or resuming a write."""
    surface = _get(client, API_SURFACE)
    try:
        limits = surface["batch_import"]["limits"]
        for key in ("validate_rows", "run_rows", "body_bytes", "result_retention_days"):
            if type(limits[key]) is not int or limits[key] < 1:
                raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise BatchImportError("Missing or invalid batch import limits in the server reference.") from exc
    return limits


def import_account(client):
    """Keep the text account ID used in existing state files, even for numeric token claims."""
    info = _get(client, TOKEN_INFO)
    user_id = info.get("user_id")
    if info.get("valid") is not True or type(user_id) not in (str, int) or not str(user_id).strip():
        raise BatchImportError("The server could not verify the import account.")
    return str(user_id)


def lookup(client, field, q="", **context):
    """Names the lookup column *field* accepts, among records the account may use."""
    params = {"field": field, "q": q, **{key: value for key, value in context.items() if value}}
    return _get(client, IMPORT_PATH + "lookup/", params)["results"]


def validate(client, model, rows, detail=False, chunk_size=None, progress=None, sleep=time.sleep):
    """Validate every row without writing; returns the merged result of all requests.

    ``{"valid", "import_model", "summary", "rows", "blocked"}``: ``rows`` has one entry per row
    (``row_id``, ``action``, ``messages``) and ``blocked`` repeats the ones a run would refuse.
    """
    rows = normalize_rows(rows)
    limits = _limits(client)
    maximum = limits["validate_rows"]
    size = maximum if chunk_size is None else min(chunk_size, maximum)
    base = {"import_model": model, "detail": bool(detail)}
    merged = {"valid": True, "import_model": model, "summary": {}, "rows": [], "blocked": []}
    for chunk in _chunks(rows, size, limits["body_bytes"], **base):
        payload = {**base, "rows": chunk}
        status, body = _request(client, IMPORT_PATH + "validate/", payload, sleep=sleep, notify=progress)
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
    path = Path(state_file).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(path) + ".lock", timeout=0):
            account = import_account(client)
            state = ImportState(path, client._base_url, model, import_id, account=account, rows=rows)
            return _resume(client, model, rows, state, _limits(client), chunk_size, progress, sleep)
    except Timeout as exc:
        raise BatchImportError(f"Another import is using {path}.") from exc


def _resume(client, model, rows, state, limits, chunk_size, progress, sleep):
    pending = [row for row in rows if state.status(row["row_id"]) not in SETTLED]
    processed = len(rows) - len(pending)
    if progress and processed:
        progress(f"{processed} rows already settled in {state.path}; {len(pending)} to send")

    base = {"import_model": model, "import_id": state.import_id}
    size = min(chunk_size, limits["run_rows"])
    # Check the whole input with the actual import_id before the first write.
    chunks = deque(_chunks(pending, size, limits["body_bytes"], **base))
    expires = state.started + timedelta(days=limits["result_retention_days"])
    stalled = 0
    while chunks:
        chunk = chunks.popleft()
        payload = {**base, "rows": chunk}
        if datetime.now(timezone.utc) >= expires:
            raise BatchImportError("Replay window expired. Reconcile this import against BrainSTEM before continuing.")
        state.attempting(chunk)
        status, body = _request(
            client, IMPORT_PATH + "run/", payload, sleep=sleep, notify=progress, expires=expires,
        )
        outcomes = body.get("rows")
        # A refusal applies to new writes only. Never infer failure for rows from an earlier attempt.
        if status == 200 or outcomes is not None:
            if (body.get("import_id") != state.import_id or body.get("import_model") != model
                    or not isinstance(outcomes, list)
                    or any(not isinstance(item, dict) or item.get("status") not in STATUSES for item in outcomes)
                    or [item.get("row_id") for item in outcomes] != [row["row_id"] for row in chunk]):
                raise BatchImportError("Unexpected import response. Check the state file and retry the same import.")
            state.record(outcomes)
        if status == 400:
            raise BatchImportError(
                _error_message(body, "The server refused the request.") + f" State file: {state.path}",
                validation=body.get("validation"), response=body,
            )
        again = [row for row, outcome in zip(chunk, outcomes) if outcome["status"] == "not_processed"]
        stalled = stalled + 1 if len(again) == len(chunk) else 0
        if stalled >= 3:
            raise BatchImportError(
                "The server processed no row in three requests; continue the import later. "
                f"State file: {state.path}"
            )
        if again:
            chunks.appendleft(again)
        processed += len(chunk) - len(again)
        if progress:
            progress(f"{processed}/{len(rows)} rows processed")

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
