"""Unit tests for batch import: rows, the state file, the request loop and the CLI.

HTTP is replaced by a small stand-in for the server's import endpoints, so no network is needed.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from brainstem_api_tools import BatchImportError, BrainstemClient
from brainstem_api_tools import batch_import
from brainstem_api_tools.brainstem_api_client import AuthenticationError

TOKEN = "test-token-abc123"
RUN_URL = "https://www.brainstem.org/api/private/import/run/"
VALIDATE_URL = "https://www.brainstem.org/api/private/import/validate/"


@pytest.fixture(autouse=True)
def _clear_brainstem_env(monkeypatch):
    monkeypatch.delenv("BRAINSTEM_API_TOKEN", raising=False)
    monkeypatch.delenv("BRAINSTEM_API_URL", raising=False)


def response(status_code=200, body=None, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = status_code < 400
    resp.headers = headers or {}
    if body is None:
        resp.json.side_effect = ValueError("no body")
    else:
        resp.json.return_value = body
    return resp


def rows(count, prefix="s"):
    return [{"row_id": f"{prefix}{n}", "values": {"session__name": f"Session {n}"}} for n in range(1, count + 1)]


class Server:
    """Answers validate and run requests the way the import endpoints do."""

    def __init__(self):
        self.requests = []          # (endpoint, payload)
        self.written = {}           # (import_id, row_id) -> outcome
        self.blocked = set()        # row ids validation refuses
        self.failing = set()        # row ids whose write fails
        self.process_per_request = None
        self.scripted = []          # responses or exceptions returned before the real answer

    def post(self, url, json=None, timeout=None):
        endpoint = url.rsplit("/import/", 1)[1]
        self.requests.append((endpoint, json))
        if self.scripted:
            item = self.scripted.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return self.validate(json) if endpoint == "validate/" else self.run(json)

    def validate(self, payload):
        result = [
            {"row_id": row["row_id"], "action": "blocked" if row["row_id"] in self.blocked else "create",
             "messages": [{"severity": "error", "code": "required", "message": "This field is required.",
                           "field": "session__name"}] if row["row_id"] in self.blocked else []}
            for row in payload["rows"]
        ]
        blocked = sum(row["action"] == "blocked" for row in result)
        return response(200, {
            "success": True, "valid": not blocked, "import_model": payload["import_model"],
            "summary": {"create": len(result) - blocked, "blocked": blocked}, "rows": result,
        })

    def run(self, payload):
        if any(row["row_id"] in self.blocked for row in payload["rows"]):
            return response(400, {"success": False, "error": "Validation failed; nothing was written.",
                                  "validation": self.validate(payload).json()})
        outcomes, processed = [], 0
        for row in payload["rows"]:
            key = (payload["import_id"], row["row_id"])
            if key in self.written:
                outcomes.append({**self.written[key], "replayed": True})
            elif self.process_per_request is not None and processed >= self.process_per_request:
                outcomes.append({"row_id": row["row_id"], "status": "not_processed", "records": []})
            elif row["row_id"] in self.failing:
                processed += 1
                outcomes.append({"row_id": row["row_id"], "status": "failed", "records": [], "error": "refused"})
            else:
                processed += 1
                outcome = {"row_id": row["row_id"], "status": "created",
                           "records": [{"op": "create", "resource": "session", "id": f"id-{row['row_id']}"}]}
                self.written[key] = outcome
                outcomes.append(outcome)
        return response(200, {"success": True, "import_model": payload["import_model"],
                              "import_id": payload["import_id"], "summary": {}, "rows": outcomes})

    def run_requests(self):
        return [payload for endpoint, payload in self.requests if endpoint == "run/"]


@pytest.fixture
def server():
    return Server()


@pytest.fixture
def client(server):
    client = BrainstemClient(token=TOKEN)
    with patch.object(client._session, "post", side_effect=server.post):
        yield client


def no_sleep(_seconds):
    pass


# ---------------------------------------------------------------------------
# rows
# ---------------------------------------------------------------------------

class TestRows:
    def test_plain_dicts_are_numbered_from_one(self):
        assert batch_import.normalize_rows([{"a": "1"}, {"a": "2"}]) == [
            {"row_id": "row-1", "values": {"a": "1"}}, {"row_id": "row-2", "values": {"a": "2"}},
        ]

    def test_explicit_ids_are_kept_and_must_be_unique(self):
        assert batch_import.normalize_rows(rows(2))[1]["row_id"] == "s2"
        with pytest.raises(ValueError, match="Duplicate row_id"):
            batch_import.normalize_rows(rows(1) + rows(1))
        with pytest.raises(ValueError, match="empty row_id"):
            batch_import.normalize_rows([{"row_id": " ", "values": {}}])

    def test_csv_rows_take_the_file_line_number_and_drop_empty_cells(self, tmp_path):
        path = tmp_path / "sessions.csv"
        path.write_text("﻿session__name,session__description\nA,first\nB,\n,\nD,\"two\nlines\"\nE,last\n",
                        encoding="utf-8")
        assert batch_import.read_rows(path) == [
            {"row_id": "row-2", "values": {"session__name": "A", "session__description": "first"}},
            {"row_id": "row-3", "values": {"session__name": "B"}},
            {"row_id": "row-6", "values": {"session__name": "D", "session__description": "two\nlines"}},
            {"row_id": "row-7", "values": {"session__name": "E", "session__description": "last"}},
        ]

    def test_csv_row_id_column_names_the_rows(self, tmp_path):
        path = tmp_path / "sessions.csv"
        path.write_text("row_id,session__name\nsheet1:12,A\n", encoding="utf-8")
        assert batch_import.read_rows(path) == [{"row_id": "sheet1:12", "values": {"session__name": "A"}}]

    def test_json_lines_accept_values_or_identified_rows(self, tmp_path):
        path = tmp_path / "rows.jsonl"
        path.write_text('{"session__name": "A", "session__extra_content": {"k": 1}}\n\n'
                        '{"row_id": "x", "values": {"session__name": "B"}}\n', encoding="utf-8")
        assert batch_import.read_rows(path) == [
            {"row_id": "row-1", "values": {"session__name": "A", "session__extra_content": {"k": 1}}},
            {"row_id": "x", "values": {"session__name": "B"}},
        ]

    def test_unreadable_files_say_why(self, tmp_path):
        bad = tmp_path / "rows.jsonl"
        bad.write_text("{not json}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="rows.jsonl:1"):
            batch_import.read_rows(bad)
        with pytest.raises(ValueError, match="Unsupported file type"):
            batch_import.read_rows(tmp_path / "rows.xlsx")


# ---------------------------------------------------------------------------
# definitions and lookups
# ---------------------------------------------------------------------------

class TestDefinitions:
    def test_definitions_and_lookup_call_their_endpoints(self):
        client = BrainstemClient(token=TOKEN)
        answers = [response(200, {"models": {"sessions": {}}}), response(200, {"results": [{"label": "C57BL/6J"}]})]
        with patch.object(client._session, "get", side_effect=answers) as get:
            assert client.import_definitions("sessions") == {"models": {"sessions": {}}}
            assert client.import_lookup("subject__strain", "C57", species="Mus musculus") == [{"label": "C57BL/6J"}]
        assert get.call_args_list[0][0][0].endswith("/api/private/import/definitions/")
        assert get.call_args_list[0][1]["params"] == {"model": "sessions"}
        assert get.call_args_list[1][1]["params"] == {"field": "subject__strain", "q": "C57",
                                                      "species": "Mus musculus"}

    def test_errors_are_explained(self):
        client = BrainstemClient(token=TOKEN)
        cases = (
            (response(400, {"error": "Unknown import model."}), ValueError, "Unknown import model"),
            (response(401, {"detail": "x"}), AuthenticationError, "brainstem login"),
            (response(403, {"detail": "OAuth tokens are restricted to /mcp"}), BatchImportError, "OAuth"),
            (response(404), BatchImportError, "does not offer batch import"),
        )
        for answer, error, message in cases:
            with patch.object(client._session, "get", return_value=answer):
                with pytest.raises(error, match=message):
                    client.import_definitions("nonsense")


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------

class TestValidate:
    def test_rows_are_validated_in_requests_of_the_given_size_and_merged(self, client, server):
        server.blocked = {"s2", "s5"}
        result = batch_import.validate(client, "sessions", rows(5), chunk_size=2)
        assert [len(payload["rows"]) for _endpoint, payload in server.requests] == [2, 2, 1]
        assert result["valid"] is False
        assert result["summary"] == {"create": 3, "blocked": 2}
        assert [row["row_id"] for row in result["rows"]] == ["s1", "s2", "s3", "s4", "s5"]
        assert [row["row_id"] for row in result["blocked"]] == ["s2", "s5"]

    def test_request_size_comes_from_the_server_limits(self, client, server):
        limits = response(200, {"limits": {"validate_rows": 3}})
        with patch.object(client._session, "get", return_value=limits):
            assert client.import_validate("sessions", rows(4))["valid"] is True
        assert [len(payload["rows"]) for _endpoint, payload in server.requests] == [3, 1]

    def test_a_refused_request_raises(self, client, server):
        server.scripted = [response(400, {"success": False, "error": "Unsupported guided import model."})]
        with pytest.raises(BatchImportError, match="Unsupported guided import model"):
            batch_import.validate(client, "nonsense", rows(1), chunk_size=10)


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------

class TestRun:
    def run(self, client, tmp_path, count=5, **options):
        options.setdefault("chunk_size", 2)
        return batch_import.run(client, "sessions", rows(count), tmp_path / "state.jsonl", sleep=no_sleep, **options)

    def test_rows_are_sent_in_small_requests_under_one_import_id(self, client, server, tmp_path):
        report = self.run(client, tmp_path)
        requests_sent = server.run_requests()
        assert [len(payload["rows"]) for payload in requests_sent] == [2, 2, 1]
        assert len({payload["import_id"] for payload in requests_sent}) == 1
        assert report["summary"] == {"created": 5}
        assert report["complete"] is True
        assert report["import_id"] == requests_sent[0]["import_id"]
        assert report["needs_attention"] == []

    def test_every_outcome_is_written_to_the_state_file(self, client, server, tmp_path):
        self.run(client, tmp_path, count=3)
        lines = [json.loads(line) for line in (tmp_path / "state.jsonl").read_text().splitlines()]
        assert lines[0]["type"] == "import"
        assert lines[0]["import_model"] == "sessions"
        assert lines[0]["server"] == "https://www.brainstem.org/"
        assert [(line["row_id"], line["status"]) for line in lines[1:]] == [
            ("s1", "created"), ("s2", "created"), ("s3", "created")]
        assert lines[1]["records"] == [{"op": "create", "resource": "session", "id": "id-s1"}]

    def test_running_again_sends_only_what_is_not_settled(self, client, server, tmp_path):
        first = self.run(client, tmp_path, count=3)
        server.requests.clear()
        again = self.run(client, tmp_path, count=5)
        assert [[row["row_id"] for row in payload["rows"]] for payload in server.run_requests()] == [["s4", "s5"]]
        assert again["import_id"] == first["import_id"]
        assert again["summary"] == {"created": 5}

    def test_rows_the_server_ran_out_of_time_for_are_sent_again(self, client, server, tmp_path):
        server.process_per_request = 1
        report = self.run(client, tmp_path, count=3, chunk_size=3)
        sent = [[row["row_id"] for row in payload["rows"]] for payload in server.run_requests()]
        assert sent == [["s1", "s2", "s3"], ["s2", "s3"], ["s3"]]
        assert report["summary"] == {"created": 3}
        assert len(server.written) == 3

    def test_a_server_that_processes_nothing_stops_the_import(self, client, server, tmp_path):
        server.process_per_request = 0
        with pytest.raises(BatchImportError, match="processed no row"):
            self.run(client, tmp_path, count=2)
        assert len(server.run_requests()) == 3

    def test_a_rate_limit_is_waited_out_and_the_request_repeated(self, client, server, tmp_path):
        waits = []
        server.scripted = [response(429, {"detail": "throttled"}, headers={"Retry-After": "7"})]
        report = batch_import.run(client, "sessions", rows(2), tmp_path / "state.jsonl", sleep=waits.append)
        assert waits == [8.0]
        assert server.run_requests()[0] == server.run_requests()[1]
        assert report["summary"] == {"created": 2}

    def test_a_long_rate_limit_stops_the_import(self, client, server, tmp_path):
        server.scripted = [response(429, {}, headers={"Retry-After": "3600"})]
        with pytest.raises(BatchImportError, match="Rate limited"):
            self.run(client, tmp_path)

    def test_a_lost_request_is_repeated_with_the_same_import_id(self, client, server, tmp_path):
        server.scripted = [requests.Timeout("slow"), response(503), requests.ConnectionError("down")]
        report = self.run(client, tmp_path, count=2)
        sent = server.run_requests()
        assert len(sent) == 4
        assert all(payload == sent[0] for payload in sent)
        assert report["summary"] == {"created": 2}

    def test_a_request_written_but_never_answered_is_not_written_twice(self, client, server, tmp_path):
        def lost_after_writing(url, json=None, timeout=None):
            server.run(json)
            raise requests.Timeout("the answer was lost")

        real_post = server.post
        calls = {"n": 0}

        def post(url, json=None, timeout=None):
            calls["n"] += 1
            return lost_after_writing(url, json, timeout) if calls["n"] == 1 else real_post(url, json, timeout)

        with patch.object(client._session, "post", side_effect=post):
            report = self.run(client, tmp_path, count=2)
        assert len(server.written) == 2
        assert report["summary"] == {"created": 2}
        lines = [json.loads(line) for line in (tmp_path / "state.jsonl").read_text().splitlines()[1:]]
        assert all(line["replayed"] for line in lines)

    def test_no_answer_at_all_gives_up_and_says_how_to_continue(self, client, server, tmp_path):
        server.scripted = [requests.ConnectionError("down")] * batch_import.MAX_ATTEMPTS
        with pytest.raises(BatchImportError, match="run the same import again"):
            self.run(client, tmp_path)

    def test_a_blocked_row_stops_the_import_and_keeps_what_was_written(self, client, server, tmp_path):
        server.blocked = {"s3"}
        with pytest.raises(BatchImportError, match="Validation failed") as error:
            self.run(client, tmp_path)
        assert [row["row_id"] for row in error.value.validation["rows"] if row["action"] == "blocked"] == ["s3"]
        state = batch_import.ImportState(tmp_path / "state.jsonl", "https://www.brainstem.org/", "sessions")
        assert sorted(state.outcomes) == ["s1", "s2"]

    def test_failed_rows_are_reported_and_sent_again_next_time(self, client, server, tmp_path):
        server.failing = {"s2"}
        report = self.run(client, tmp_path, count=3)
        assert report["summary"] == {"created": 2, "failed": 1}
        assert report["complete"] is False
        assert report["needs_attention"] == [{"row_id": "s2", "status": "failed", "error": "refused", "records": []}]
        server.failing = set()
        server.requests.clear()
        report = self.run(client, tmp_path, count=3)
        assert [[row["row_id"] for row in payload["rows"]] for payload in server.run_requests()] == [["s2"]]
        assert report["complete"] is True

    def test_unknown_and_partial_rows_are_left_for_a_person(self, client, server, tmp_path):
        state = batch_import.ImportState(tmp_path / "state.jsonl", "https://www.brainstem.org/", "sessions")
        state.record([
            {"row_id": "s1", "status": "unknown", "records": []},
            {"row_id": "s2", "status": "partial", "error": "second record refused",
             "records": [{"op": "create", "resource": "session", "id": "id-s2"}]},
        ])
        report = self.run(client, tmp_path, count=3)
        assert [[row["row_id"] for row in payload["rows"]] for payload in server.run_requests()] == [["s3"]]
        assert report["summary"] == {"unknown": 1, "partial": 1, "created": 1}
        assert [row["row_id"] for row in report["needs_attention"]] == ["s1", "s2"]
        assert report["complete"] is False

    def test_a_state_file_belongs_to_one_model_and_server(self, client, server, tmp_path):
        self.run(client, tmp_path, count=1)
        with pytest.raises(BatchImportError, match="belongs to another import"):
            batch_import.run(client, "subjects", rows(1), tmp_path / "state.jsonl", sleep=no_sleep)
        other = BrainstemClient(token=TOKEN, url="http://127.0.0.1:8000")
        with pytest.raises(BatchImportError, match="belongs to another import"):
            batch_import.run(other, "sessions", rows(1), tmp_path / "state.jsonl", sleep=no_sleep)
        not_state = tmp_path / "notes.jsonl"
        not_state.write_text('{"hello": 1}\n', encoding="utf-8")
        with pytest.raises(BatchImportError, match="not an import state file"):
            batch_import.run(client, "sessions", rows(1), not_state, sleep=no_sleep)

    def test_client_method_passes_through(self, client, server, tmp_path):
        report = client.import_rows("sessions", [{"session__name": "A"}], tmp_path / "state.jsonl",
                                    import_id="my-import-0001")
        assert server.run_requests()[0] == {
            "import_model": "sessions", "import_id": "my-import-0001",
            "rows": [{"row_id": "row-1", "values": {"session__name": "A"}}],
        }
        assert report["summary"] == {"created": 1}


# ---------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------

class TestCLI:
    def cli(self, argv, client, stdin_tty=False):
        import brainstem_api_tools.cli as cli_module
        with patch("brainstem_api_tools.cli.BrainstemClient", return_value=client), \
             patch("sys.argv", ["brainstem", "--token", TOKEN, "import", *argv]), \
             patch("sys.stdin.isatty", return_value=stdin_tty):
            with pytest.raises(SystemExit) as exit_info:
                cli_module.main()
        return exit_info.value.code

    @pytest.fixture
    def source(self, tmp_path):
        path = tmp_path / "sessions.csv"
        path.write_text("session__name\nA\nB\nC\n", encoding="utf-8")
        return path

    def state_file(self, source):
        return source.with_name(source.name + ".sessions.import-state.jsonl")

    def test_models_and_fields_print_the_definitions(self, capsys):
        client = MagicMock()
        client.import_definitions.return_value = {"models": {"sessions": {"label": "Sessions"}}}
        assert self.cli(["models"], client) == 0
        client.import_definitions.assert_called_with()
        assert self.cli(["fields", "sessions"], client) == 0
        client.import_definitions.assert_called_with("sessions")
        assert '"Sessions"' in capsys.readouterr().out

    def test_lookup_passes_context(self):
        client = MagicMock()
        client.import_lookup.return_value = []
        assert self.cli(["lookup", "subject__strain", "--q", "C57", "--context", "species=Mus musculus"], client) == 0
        client.import_lookup.assert_called_once_with("subject__strain", "C57", species="Mus musculus")

    def test_validate_exits_2_when_rows_are_blocked(self, client, server, source, capsys):
        server.blocked = {"row-3"}
        with patch.object(client._session, "get", return_value=response(200, {"limits": {"validate_rows": 500}})):
            assert self.cli(["validate", "sessions", str(source)], client) == 2
        assert json.loads(capsys.readouterr().out)["blocked"][0]["row_id"] == "row-3"
        assert server.run_requests() == []

    def test_run_writes_nothing_without_confirmation(self, client, server, source, capsys):
        with patch.object(client._session, "get", return_value=response(200, {"limits": {"validate_rows": 500}})):
            assert self.cli(["run", "sessions", str(source)], client) == 1
        assert "--yes" in capsys.readouterr().err
        assert server.run_requests() == []
        assert not self.state_file(source).exists()

    def test_run_writes_nothing_when_a_row_is_blocked(self, client, server, source):
        server.blocked = {"row-2"}
        with patch.object(client._session, "get", return_value=response(200, {"limits": {"validate_rows": 500}})):
            assert self.cli(["run", "sessions", str(source), "--yes"], client) == 2
        assert server.run_requests() == []

    def test_run_validates_writes_and_continues(self, client, server, source, capsys):
        with patch.object(client._session, "get", return_value=response(200, {"limits": {"validate_rows": 500}})):
            assert self.cli(["run", "sessions", str(source), "--yes", "--chunk-size", "2"], client) == 0
            report = json.loads(capsys.readouterr().out)
            assert report["summary"] == {"created": 3}
            assert report["state_file"] == str(self.state_file(source))
            assert [len(payload["rows"]) for payload in server.run_requests()] == [2, 1]

            # A second run finds everything settled: no validation, no confirmation, no request.
            server.requests.clear()
            assert self.cli(["run", "sessions", str(source)], client) == 0
            assert server.requests == []

    def test_run_exits_1_when_rows_need_attention(self, client, server, source):
        server.failing = {"row-3"}
        with patch.object(client._session, "get", return_value=response(200, {"limits": {"validate_rows": 500}})):
            assert self.cli(["run", "sessions", str(source), "--yes"], client) == 1

    def test_a_missing_file_is_an_error_not_a_traceback(self, client, tmp_path, capsys):
        assert self.cli(["validate", "sessions", str(tmp_path / "nope.csv")], client) == 1
        assert "Error:" in capsys.readouterr().err
