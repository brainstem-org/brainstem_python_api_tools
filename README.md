# BrainSTEM Python API Tools

The `brainstem_python_api_tools` is a Python toolset for interacting with the [BrainSTEM](https://www.brainstem.org/) API, designed for researchers and developers working with neuroscience data.

## Installation
You can install the package using `pip`:
```bash
pip install brainstem_python_api_tools
```

## Authentication

Authentication uses a **browser-based device authorization flow** that supports two-factor authentication (2FA). No credentials are entered into the tool itself.

```python
from brainstem_api_tools import BrainstemClient

# First run: opens a browser window for secure login.
# The token is cached at ~/.config/brainstem/token and reused automatically.
client = BrainstemClient()
```

To skip the browser flow, pass a token directly:
```python
client = BrainstemClient(token="YOUR_TOKEN")
```

For headless environments (no browser available):
```python
client = BrainstemClient(headless=True)  # prints a URL + code to enter manually
```

### Access levels

Every token has an access level, chosen on the approval page of the login (or on the
[token page](https://www.brainstem.org/private/users/tokens/) when you create a token yourself):

| Level | The token works as | It may |
|---|---|---|
| Read only | a member | read the records you have access to |
| Read and write (preselected) | a contributor | also create records, and change and delete what a project or lab resource contains (sessions, subjects, procedures, logs and their entries, equipment, stock) |
| Full access | you, with your own role (manager or owner where you are one) | also change or delete a project, lab resource (setup, inventory, protocol, license, data storage, behavioral assay) or laboratory itself, make it public or private, and change who has access (its `users` and `groups` fields) |

The level is a ceiling on your role, never more than it: a Full access token on a project where you are a
contributor still works as a contributor.

- Groups, invitations, join requests and leaving a project or lab resource also need Full access.
- A Read and write token can create a project or lab resource but not change it afterwards, so send every
  field in the create.
- A call beyond the token's level returns `403` with a message saying what it lacks; log in again
  (`brainstem logout`, then `brainstem login`) and choose a higher level.
- Tokens created before access levels existed keep full access.

To read public data without logging in (no token is sent; only `portal='public'` works):
```python
client = BrainstemClient(anonymous=True)
client.load("project", portal="public", load_all=True)
```

To connect to a different server (e.g. a local development instance):
```python
client = BrainstemClient(url="http://127.0.0.1:8000/")
```

The client and the CLI also read two environment variables when no `token` / `url` is given:

- `BRAINSTEM_API_TOKEN`: API token, used before the cached token.
- `BRAINSTEM_API_URL`: server base URL (default `https://www.brainstem.org/`).

> **Security note:** The cached token file is stored with owner-read-only permissions (`0600`). Treat it like a password and do not commit it to version control.

## Getting Started
To get started with the BrainSTEM API tools, please refer to the tutorial script provided:

- **Tutorial:** `brainstem_api_tutorial.py`

The tutorial demonstrates how to:

- **Authenticate:** Load the client and authenticate via your browser.
- **Load Data:** Load sessions and filter data using flexible options.
- **Paginate:** Retrieve large datasets page by page (`limit` / `offset`) or all at once (`load_all=True`).
- **Convenience Loaders:** Use `load_session()`, `load_subject()`, etc. for common queries.
- **Update Entries:** Modify existing records and update them in the database.
- **Create Entries:** Submit new data entries with required fields.
- **Delete Entries:** Remove records by ID.
- **Load Public Data:** Access public projects and data using the public portal.

## Example Usage
```python
from brainstem_api_tools import BrainstemClient

client = BrainstemClient()

# Load sessions sorted by name
response = client.load('session', sort=['name'])
print(response.json())

# Filter and include related data
response = client.load(
    'session',
    filters={'name.icontains': 'Rat'},
    sort=['-name'],
    include=['projects'],
)

# Paginate results (manual). The API pages with page/per_page: limit is sent
# as per_page (1 to 500, default 100) and offset is converted to a page number,
# so offset must be a multiple of limit. Here: page 2 of 20 records.
page2 = client.load('session', limit=20, offset=20).json()
print(page2['meta'])  # {'page': 2, 'per_page': 20, 'total_results': ..., 'total_pages': ...}

# Auto-paginate — fetches every page and returns a merged dict. Records of
# sideloaded relations (include=[...]) are merged per key as well.
all_sessions = client.load('session', load_all=True)

# Convenience loaders — sensible defaults with named filter kwargs. Their
# filters send the bare field (filter{projects}=<uuid>), which every server accepts.
# load_session sideloads dataacquisition, behaviors, manipulations, epochs
sessions = client.load_session(name='Rat', load_all=True)

# One record with its related records: include works with id as well
loaded = client.load_session(id='<session-uuid>').json()
session, recordings, epochs = loaded['session'], loaded.get('data_acquisitions', []), loaded.get('epochs', [])

# load_subject sideloads procedures and subjectlogs
subjects = client.load_subject(sex='M', projects='<project-uuid>', load_all=True)

# load_project sideloads sessions, subjects, collections, cohorts
projects = client.load_project(name='MyProject')

# load_behavior / load_dataacquisition / load_manipulation scope by session UUID
behaviors = client.load_behavior(session='<session-uuid>', load_all=True)

# load_procedure / load_subjectlog scope by subject UUID; load_procedurelog by
# procedure, load_equipment by setup and load_strain by species UUID.
procedures = client.load_procedure(subject='<subject-uuid>', load_all=True)

# Create a record
client.save('session', data={'name': 'New session', 'projects': ['<project-uuid>']})

# Update a record
client.save('session', id='<session-uuid>', data={'description': 'updated'})

# Sending a list field replaces the whole list. Lists read with include (and
# the convenience loaders' default includes) hold only records you may read,
# so read the record without include before changing one:
session = client.load('session', id='<session-uuid>').json()['session']
client.save('session', id='<session-uuid>',
            data={'projects': session['projects'] + ['<project-uuid>']})

# Delete a record (users with access can restore it from the deleted items in
# the web app). Deleting a project or lab resource itself needs full access.
client.delete('session', id='<session-uuid>')

# Make a project or lab resource public or private (needs a token with full
# access). This is the only way to publish: is_public=True in save() is refused
# for a private record.
client.set_visibility('project', id='<project-uuid>', is_public=True)
```

### Specimens, interfaces and materials

Specimen sets and specimens (`stem`), experimental interfaces, material usages and specimen procedures/logs (`modules`), and anatomical regions (`taxonomies`) load like any other model:

```python
specimen_sets = client.load('specimenset', filters={'projects': '<project-uuid>'}, load_all=True)
interfaces = client.load('experimentalinterface', load_all=True)
```

### Species, strains and brain regions

```python
# Search species and strains by common name as well as scientific name
mice = client.load_species(popular_name='mouse').json()
strains = client.load_strain(popular_name='black 6').json()

# Brain regions are anatomical regions; find one by acronym, then list its subregions
ca1 = client.load_anatomicalregion(acronym='CA1').json()['anatomical_regions'][0]
subregions = client.load_anatomicalregion_descendants(ca1['id']).json()['anatomical_regions']
for region in subregions:
    print(region['depth'], region['acronym'], region['name'])
```

`brainregion` and `load_brainregion()` are deprecated names for `anatomicalregion` and `load_anatomicalregion()`. They still work, with a `FutureWarning`, and load anatomical regions.

### Extra fields

**Extra fields** are named, typed values such as `nTrials` or `spikeSorted`. One is defined once, for a
project (or for the stock of an inventory or the equipment of a setup), and the project's sessions, subjects,
specimen sets and the records under them then carry a value for it. The definitions are the `extrafield`
model. Records that carry extra fields return four fields:

| Field | Holds | On `save()` |
|---|---|---|
| `extra_fields` | values of the defined extra fields, as `{name: value}` | merged: a name you leave out keeps its value, `None` removes it |
| `extra_field_units` | unit per name, for the extra fields that have one | read-only |
| `extra_field_ids` | ids of the `extrafield` records behind the values, as far as you may open them | read-only |
| `free_form_fields` | keys and values without a definition | replaced as a whole: send every key you want to keep |

```python
# The extra fields you can read, with label, type, unit and options
definitions = client.load('extrafield', filters={'record_kind': 'session'}, load_all=True)['extrafields']

# Values come back by name; sideload the definitions behind them with include
loaded = client.load('session', id='<session-uuid>', include=['extra_field_ids']).json()
print(loaded['session']['extra_fields'], loaded['session']['extra_field_units'])

# Filter on a value. It is compared as the extra field's type (number, date, yes/no, text or choice).
many_trials = client.load('session', filters={'extra_fields.nTrials.gt': 100}, load_all=True)
without_value = client.load('session', filters={'extra_fields.nTrials.isnull': 'true'}, load_all=True)
rig_b = client.load('session', filters={'free_form_fields.rig': 'B'}, load_all=True)

# Set one value and remove another; the other extra fields of the record stay as they are
client.save('session', id='<session-uuid>', data={'extra_fields': {'nTrials': 120, 'criterionReached': None}})
```

A name is the extra field's `key`. Where you can read two extra fields with the same key, the bare key names
the standard one, or else the oldest, and the other is named `<key>__<first eight characters of its id>`. The
server refuses a name that is no extra field you can read, in a filter and in `save()`; a value without a
definition belongs in `free_form_fields`. In a batch import the free keys go in the model's
`<record>__free_form_fields` column, as a JSON object (see the model pages).

`free_form_fields` is what `extra_fields` held before BrainSTEM had defined extra fields: if your scripts wrote
free keys to `extra_fields`, write them to `free_form_fields` now, or define the extra field first.

### Known limitations

- The `extrafield` model, `extra_field_units`, `extra_field_ids`, `free_form_fields` and the
  `extra_fields.<name>` / `free_form_fields.<key>` filters need a server with defined extra fields (export
  format 3.0), such as www.brainstem.org. `client.load('extrafield')` needs version 2.3.0 of this client.
- Specimen-era models (specimen sets, specimens, experimental interfaces, material usages, anatomical regions, ...), `popular_name` and region descendants need a server with the specimen release. Older servers answer 404 for those models and 400 for a `popular_name` filter.
- `offset` must be a multiple of the page size (`limit`, default 100), and a page holds at most 500 records. Use `load_all=True` to get everything.
- Lists read with `include` show only the related records you may read; see the note on `save` above.

## Exporting projects and sessions

`export_project()` returns a whole project as one JSON-serializable dict. It is the same file as the JSON download on the BrainSTEM website (**Project → Download → JSON**). Use it for backups, NWB conversion, external integrations or analysis pipelines. You need read access to the project.

```python
import json

export = client.export_project('<project-uuid>')

print(export['export_info']['format_version'], export['export_info']['counts'])
for record in export['records']['stem.session']:
    print(record['pk'], record['fields']['name'])

with open('project_backup.json', 'w') as f:
    json.dump(export, f)
```

### Session exports

`export_session()` exports one session and everything it touches: the content of one NWB file. You need read access to one of the session's projects.

```python
export = client.export_session('<session-uuid>')
```

The file has the same format as a project export, with `export_info['scope'] == 'session'`. It contains:

- the session with its data acquisitions, manipulations, behaviors and epochs;
- the subjects and specimen sets linked to the session, with their full procedure and log history;
- the session's projects you can read (`export_info['project_ids']`; a session can belong to several);
- the lab resources, catalog entries and users these records reference.

A subject's procedure history is complete, including procedures after the session, so filter by date where that matters.

### Large exports

Large exports can take longer than the server's 30-second request limit. For those, pass `background=True`: the server builds the export as a job, the client waits for it and downloads the result, and you also get an email when it is ready.

```python
export = client.export_project('<project-uuid>', background=True)
export = client.export_session('<session-uuid>', background=True)
```

### Format

Both exports have this structure:

```text
{
  "export_info": {
    "format_version": "3.0",
    "exported_at": "<ISO 8601 UTC timestamp>",
    "scope": "project",              # or "session"
    "project_id": "<project uuid>",  # null for a session export
    "project_ids": ["<project uuid>", ...],
    "session_id": null,              # the session's uuid for a session export
    "lab_resources": "<which lab resources are included>",
    "restricted": {"personal_attributes.datastorage": [{"pk": "<uuid>", "name": "Lab server"}], ...},
    "record_count": 2344,
    "counts": {"stem.project": 1, "stem.subject": 21, ...}
  },
  "records": {
    "stem.project": [{"model": "stem.project", "pk": "<uuid>", "fields": {...}}],
    "stem.subject": [...],
    "stem.session": [...],
    ...
  }
}
```

- `records` is keyed by model label (`app_label.model_name`). Every label is always present, with an empty list when there are no such records.
- Links to other records are primary keys. Many-to-many links are sorted lists of primary keys. Referenced catalog entries (species, brain regions, suppliers, ...) and users (names only) are included in the file.
- Lab resources (setups, data storages, equipment, protocols, ...) are included when you can read them and the exported records use them. Two people exporting the same project can therefore get different lab resources. Referenced lab resources you cannot read are listed by name in `export_info['restricted']`.
- Extra fields (format 3.0 and later): `stem.extrafield` holds the extra fields the exported records use, and
  every value is a record of its own, written right after the record it belongs to (`stem.sessionfieldvalue`,
  `stem.subjectfieldvalue`, `modules.behaviorfieldvalue`, ...). It names the record, the `definition` and the
  value in the column of its type (`value_number`, `value_integer`, `value_text`, `value_boolean` or
  `value_date`). Keys and values without a definition are in the record's `free_form_fields`.
- www.brainstem.org writes format 3.0. A minor format version (3.1, ...) only adds labels and keys, so ignore
  any you don't recognise. A major version changes names: 3.0 renamed `extra_content_json` to
  `free_form_fields`, so code that reads a file numbered 2.x finds the free keys under the old name. The
  client returns the export as the server sent it and works with every version; check
  `export_info['format_version']` in code that reads the records. The server's reference page
  `export-format.md` (`brainstem reference export-format.md`) lists every label.

Problems raise `ExportError` with a readable message, for example when the project or session doesn't exist or you can't read it, a background job fails, or the server doesn't support exports yet.

## Batch import

`import_validate` and `import_rows` create many records from the rows of a table through the server's import
endpoints, with the same validation and write rules as the import tool in the web app. They need a server that
offers account-aware batch import (see `batch-import.md`, reference format 1.6 or later). Validation works with
read access. Running requires write access. Check the model page for any additional access requirements.

Open `/reference/batch-import.md` and `/reference/batch-import/sessions.md` on your server to see models,
columns and choices without signing in. The client reads limits from the public reference and verifies
the account with `/api/auth/token/info/` before starting or resuming a write.

```python
client.import_lookup("subject__strain", "C57", species="Mus musculus")

rows = [
    {"project__name": "Place cells", "session__name": "M03_2026-03-02", "session__session_type": "subject",
     "session__subjects": "M03"},
    {"project__name": "Place cells", "session__name": "M03_2026-03-03", "session__session_type": "subject",
     "session__subjects": "M03"},
]

# 1. Check every row. Nothing is written.
check = client.import_validate("sessions", rows)
for row in check["blocked"]:
    print(row["row_id"], [m["message"] for m in row["messages"]])

# 2. Write, a few rows per request. Every row's outcome goes to the state file as it happens.
if check["valid"]:
    report = client.import_rows("sessions", rows, state_file="sessions.import-state.jsonl", progress=print)
    print(report["summary"], report["needs_attention"])
```

The client respects the server's row and byte limits, bounds retries and rate-limit waits, and locks each
state file for a single writer. A run can append to existing records. Review the validation actions first.
A returned update ID may identify an existing parent. Never delete that parent to undo an append.
For collections, supply the existing collection UUID in `collection__id` to append missing sessions.
Omit it when creating a collection. A name match alone cannot add sessions.

**Continuing an import.** Use the same server, account, model, input and state file. The journal stores row
fingerprints before sending a request. Keep the row IDs stable and correct only rows confirmed unwritten.
Plain dictionaries use positional IDs. Do not insert, remove or reorder those rows during an import.
If the state is missing or damaged, the replay window has expired or cached receipts may be lost, check BrainSTEM
before taking further action. A missing file starts a new import and can create duplicates.

**Rows that need attention** are listed in the report: `failed` (not written; correct the row and run again),
`partial` (some of the row's records were written before it failed) and `unknown` (an unavailable or pending
outcome, so check the records before taking further action). A request with a blocked row is
refused as a whole and raises `BatchImportError`, whose `validation` says which rows and why.
On a retry, the state file keeps any earlier receipts returned with a refusal. Only correct rows the server
confirmed were unwritten.

Import one model at a time, records that others refer to first (projects, then subjects, then sessions, then what
belongs to a session), and validate each model after the ones before it have been written.

From a shell, with a CSV file (header = column names, optional `row_id` column) or a JSON Lines file:

```bash
brainstem reference batch-import.md              # import models and their required columns
brainstem reference batch-import/sessions.md     # columns of one model
brainstem import validate sessions sessions.csv  # check only; exit code 2 when rows are blocked
brainstem import run sessions sessions.csv       # validate, ask, then write; run again to continue
```

`brainstem import run` keeps its state in `<file>.<model>.import-state.jsonl` (`--state` to choose), asks before
writing unless `--yes` is given, and prints the report as JSON.

## Agent reference

The server describes its own API and data model (resources, fields, relationships, JSON schemas, guides) at
`/reference/`. It is written for AI agents, public, and needs no token:

```python
print(client.agent_reference())                            # index of all pages
print(client.agent_reference("resources/session.md"))      # one resource
print(client.agent_reference("guides/query-planning.md"))  # a guide
```

```bash
brainstem reference rules.md
```

## Command-line Interface

After installation a `brainstem` command is available in your shell.

### Authentication
```bash
# Authenticate (opens browser) and cache token
brainstem login

# Headless — prints URL + code instead of opening browser
brainstem login --headless

# Connect to a local dev server
brainstem login --url http://127.0.0.1:8000/

# Remove cached token
brainstem logout
```

### Loading data
```bash
# Load all sessions (private portal)
brainstem load session

# Filter, sort and embed related data
brainstem load session --filters name.icontains=Rat --sort -name --include projects

# Load a single record by UUID
brainstem load session --id <uuid>

# Manual pagination (page 2, 20 records per page)
brainstem load session --per-page 20 --page 2
brainstem load session --limit 20 --offset 20   # equivalent

# Fetch every page and print one merged JSON object
brainstem load session --all

# Public portal
brainstem load project --portal public
```

### Creating and updating records
```bash
# Create a new session
brainstem save session --data '{"name":"New session","projects":["<uuid>"]}'

# Update an existing record
brainstem save session --id <uuid> --data '{"description":"updated"}'
```

### Deleting records
```bash
brainstem delete session --id <uuid>

# Deleting a project or lab resource itself needs a token with full access;
# choose it on the approval page of `brainstem login`
brainstem delete project --id <uuid>
```

All subcommands accept `--token`, `--headless`, and `--url` to override defaults (`--token` and `--url` default to `$BRAINSTEM_API_TOKEN` and `$BRAINSTEM_API_URL`). `brainstem login` never prints the token; it reports where it is cached.

## Contributing
Contributions are welcome! Feel free to open issues or submit pull requests on GitHub.

## License
This project is licensed under the MIT License. See the `LICENSE` file for more details.
