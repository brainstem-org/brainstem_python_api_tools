# Changelog

## 2.3.0 (2026-12-28)

Batch imports require a server with account-aware resumption (agent reference format 1.6).
The `extrafield` model and the extra field filters require a server with defined extra fields (export
format 3.0). Other methods still support the same servers as 2.2.0.

### Added
- `import_lookup()`, `import_validate()` and `import_rows()` support table imports.
  The runner respects row and byte limits, bounds retries and records each outcome in a locked state file.
  It checks the account, model, input and replay window before continuing. Reconcile any older state files
  with BrainSTEM before resuming.
- `brainstem import lookup | validate | run` provides the same workflow for CSV or JSON Lines.
  Use `brainstem reference batch-import.md` and its model pages for public field discovery.
- The client now depends on `filelock` to prevent simultaneous writers using the same state file.
- `client.set_visibility(model, id=..., is_public=...)` makes a project or lab resource public or private.
  It needs a BrainSTEM server with token access levels (Read only, Read and write, Full access). There it is
  the only way for a token to publish: the server refuses `is_public: True` in `save()` for a private record.
- The model `extrafield` (`/api/{portal}/stem/extrafield/`, response keys `extrafield` / `extrafields`): the
  definitions of a project's extra fields. `client.load("extrafield")` and `brainstem load extrafield` raised
  "Unknown model" before. With it the client addresses every resource the server lists in
  `reference/data/api_surface.json`.
- `load_publication(title=...)` filters publications by title.

### Changed
- Documentation and docstrings describe extra fields as the server now returns them. `extra_fields` holds the
  values of the defined extra fields as `{name: value}` and is merged on `save()` (`None` removes a value);
  `extra_field_units` and `extra_field_ids` are read-only; `free_form_fields` holds keys and values without a
  definition and is replaced as a whole. Lists filter on them with
  `filters={"extra_fields.<name>.<operator>": ...}` and `filters={"free_form_fields.<key>": ...}`; `load()`
  always sent such keys unchanged, and tests now cover it. Scripts that wrote free keys to `extra_fields`
  write them to `free_form_fields` now.
- Documentation describes exports as format 3.0, which www.brainstem.org writes: `stem.extrafield` records,
  one `...fieldvalue` record per value, and `extra_content_json` renamed `free_form_fields`. The client
  returns an export as the server sent it and does not depend on the format version, so it reads 2.x and 3.x
  files alike; code that reads the records should check `export_info["format_version"]`.
- Documentation and docstrings describe the token access levels. Read and write works as a contributor: it
  creates records, and changes and deletes what a project or lab resource contains. Full access works with
  the account's own role and is needed to change or delete a project, lab resource or laboratory itself, to
  make it public or private, to change its `users`/`groups`, and for groups, invitations, join requests and
  leaving. A call beyond the token's level returns 403 with the server's message. The login prints a
  reminder to choose the access level on the approval page, where Read and write is preselected.

### Fixed
- `load_publication(name=...)` sent `filter{name.icontains}`, which the server refuses with 400 because a
  publication has a `title` and no `name`. `name` is now sent as a title filter, like the new `title`.
- The tutorial notebook read the anonymous project list under `project`; the response key is `projects`.

## 2.2.0 (2026-12-09)

Not published on its own: these changes reached PyPI with 2.3.0.

### Changed
- Python 3.10 or newer is required (was 3.8). Python 3.8 and 3.9 are past their end of life and are no longer
  available on the test runners; 2.1.1 remains the last release that installs on them. The tests run on 3.10,
  3.12 and 3.14.

### Fixed
- `load(model, id=..., include=[...])` now sends the includes, so the related records of a single record are
  sideloaded as they are for a list. Before, `include` was dropped whenever `id` was set, and the convenience
  loaders returned one record without their default includes: `load_session(id=...)` came back without its
  data acquisitions, behaviors, manipulations and epochs.

## 2.1.1 (2026-11-08)

### Removed
- The models `dataacquisitionprocedure` and `admingroup`: BrainSTEM no longer serves them, so loading them
  now raises "Unknown model" instead of requesting a route that returns 404.

### Changed
- Documentation describes exports as format 2.x; www.brainstem.org writes 2.2, in which recordings link to
  biology through experimental interfaces only. The client reads any 2.x export unchanged.

## 2.1.0 (2026-11-07)

Server requirements: BrainSTEM with the `specimen-1` data model, the project/session export API
(format 2.1) and the public agent reference (`/reference/`, format 1.x).

### Added
- `export_project()` and `export_session()`: download a project or session export (format 2.1),
  directly or as a background job (`background=True`) that the client polls and downloads.
  Problems raise `ExportError`.
- `agent_reference(page)` and the `brainstem reference <page>` command: read the server's public
  agent reference without a token.
- `BrainstemClient(anonymous=True)`: read public data without logging in.
- Routes for the specimen data model (`specimenset`, `specimen`, `specimenprocedure`,
  `specimenproceduretemplate`, `specimenlog`), interfaces, materials, episodes, coordinates and
  anatomical references; `brainregion` remains as a deprecated alias of `anatomicalregion`.
- `limit`/`offset` and `--per-page`/`--page` paging, `load_all=True` merging of sideloaded lists.

### Changed
- The `tags` filter of `load_project`, `load_subject`, `load_session`, `load_collection` and
  `load_cohort` filters by tag name
  (`filter{tags.name}`), which the server now supports; tag ids were never returned by the API.
- Device-flow errors returned by the server with a non-2xx status (`invalid_device_code`,
  `token_error`) raise `AuthenticationError` instead of `requests.HTTPError`.

## 2.0.0

- Browser-based device authorization with 2FA; token cached at `~/.config/brainstem/token`.
- `brainstem` command-line interface (`login`, `logout`, `load`, `save`, `delete`).
