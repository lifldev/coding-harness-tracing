"""Synthetic exporter contract checks; no private sessions or backend calls."""

import copy
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from core import common
from core import work_context as wc

record_ticket = wc.record_ticket


@pytest.fixture(autouse=True)
def isolate_work_context(monkeypatch):
    for key in (
        "HARNESS_TICKET",
        "AUTOLOOP_TICKET_ID",
        "HARNESS_PR",
        "HARNESS_RUN_ID",
        "HARNESS_TRACE_CONTEXT",
        "HARNESS_AGENT_ROLE",
        "ORCA_TERMINAL_HANDLE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(wc, "_SESSION_CWDS", {})
    monkeypatch.setattr(wc, "record_ticket", lambda *args: None)
    monkeypatch.setattr(wc.socket, "gethostname", lambda: "test-host.example.org")
    wc.git_context.cache_clear()
    yield
    wc.git_context.cache_clear()


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/ExampleClient/app.git",
        "https://github.com/ExampleClient/app",
        "ssh://git@github.com/ExampleClient/app.git",
        "ssh://git@github.com:2222/ExampleClient/app.git",
        "git@github.com:ExampleClient/app.git",
        "github.com:ExampleClient/app",
        "git://github.com/ExampleClient/app.git",
    ],
)
def test_remote_forms(remote):
    assert wc.parse_remote(remote) == "ExampleClient/app"


@pytest.mark.parametrize(
    "remote", ["", "/local/repo.git", "../repo", "file:///local/repo.git", "https://github.com/owner", "ssh://[broken"]
)
def test_unknown_remotes(remote):
    assert wc.parse_remote(remote) == ""


@pytest.fixture
def config(monkeypatch):
    cfg = {
        "project_routes": [
            {"owner": "exampleclient", "project": "client"},
            {"owner": "ExampleClient", "project": "later"},
        ],
        "default_project": "personal",
        "harnesses": {
            h: {"target": "phoenix", "endpoint": "http://fixture", "project_name": h} for h in ("claude-code", "codex")
        },
    }
    monkeypatch.setattr("core.config.load_config", lambda: cfg)
    return cfg


def payload(harness="codex", cwd="/synthetic/repo"):
    attrs = {"session.id": "fixture-session"}
    if cwd:
        attrs["codex.cwd"] = cwd
    return common.build_span("Turn", "CHAIN", "1" * 16, "2" * 32, attrs=attrs, service_name=harness)


def attrs_of(span):
    return {a["key"]: a["value"].get("stringValue") for a in span["attributes"]}


def spans_of(data):
    return [s for rs in data["resourceSpans"] for ss in rs["scopeSpans"] for s in ss["spans"]]


@pytest.fixture
def git(monkeypatch):
    calls = []

    def run(command, **kwargs):
        assert command[:3] == ["git", "-C", "/synthetic/repo"]
        assert kwargs == {"capture_output": True, "text": True, "timeout": 1, "check": True}
        calls.append(command)
        return SimpleNamespace(
            stdout="git@github.com:ExampleClient/app.git\n" if command[3] == "remote" else "feature/ab-894-next/AB-12\n"
        )

    monkeypatch.setattr(wc.subprocess, "run", run)
    return calls


def test_routing_precedence(config, git, monkeypatch):
    data = payload()
    assert common.resolve_backend(data)["project_name"] == "client"
    assert common.resolve_backend(data)["project_name"] == "client"
    assert len(git) == 2
    monkeypatch.setenv("PHOENIX_PROJECT_NAME", "sandbox")
    assert common.resolve_backend(data)["project_name"] == "sandbox"
    monkeypatch.delenv("PHOENIX_PROJECT_NAME")
    config["project_routes"] = []
    assert common.resolve_backend(data)["project_name"] == "personal"
    config.pop("default_project")
    assert common.resolve_backend(data)["project_name"] == "codex"
    monkeypatch.setenv("ARIZE_API_KEY", "synthetic")
    monkeypatch.setenv("ARIZE_SPACE_ID", "synthetic")
    monkeypatch.setenv("ARIZE_PROJECT_NAME", "sandbox")
    assert common.resolve_backend(data)["project_name"] == "sandbox"


@pytest.mark.parametrize(
    "failure",
    [
        OSError("no git"),
        subprocess.TimeoutExpired("git", 1),
        subprocess.CalledProcessError(1, "git"),
        ValueError("embedded null byte"),
    ],
)
def test_git_failure_still_exports(config, monkeypatch, failure):
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise failure

    monkeypatch.setattr(wc.subprocess, "run", fail)
    sent = []
    monkeypatch.setattr(common, "otlp_json_to_protobuf", lambda p: sent.append(p) or b"fixture")
    monkeypatch.setattr(common, "_post_otlp", lambda *args: True)
    assert common.send_span(payload())
    assert common.send_span(payload())
    assert len(calls) == 2
    attrs = attrs_of(spans_of(sent[0])[0])
    assert attrs["work.client"] == "personal"
    assert "work.repo" not in attrs and "work.branch" not in attrs


@pytest.mark.parametrize(
    "environment, expected",
    [
        ({}, "AB-894"),
        ({"AUTOLOOP_TICKET_ID": "AB-2"}, "AB-2"),
        ({"HARNESS_TICKET": "CD-3", "AUTOLOOP_TICKET_ID": "AB-2"}, "CD-3"),
    ],
)
def test_ticket_precedence(monkeypatch, environment, expected):
    for k, v in environment.items():
        monkeypatch.setenv(k, v)
    assert wc.work_attributes("codex", "personal", {"work.branch": "feature/ab-894/ZZ-9"})["work.ticket"] == expected


@pytest.mark.parametrize(
    "environment, expected",
    [({}, "lf-ecgb"), ({"AUTOLOOP_TICKET_ID": "AB-2"}, "AB-2"), ({"HARNESS_TICKET": "CD-3"}, "CD-3")],
)
def test_work_record_ticket_precedes_branch(monkeypatch, environment, expected):
    for k, v in environment.items():
        monkeypatch.setenv(k, v)
    facts = {"work.branch": "feature/ab-894", "work.ticket": "lf-ecgb"}
    assert wc.work_attributes("codex", "personal", facts)["work.ticket"] == expected


LS = ["/abs/harness-core", "trk", "work", "ls", "--json"]
WHICH = ["/abs/harness-core", "trk", "work", "which", "/synthetic/repo", "--json"]


def record(ticket, session="", since="2026-01-01T00:00:00+00:00", **fields):
    return {
        "tracker": "beads",
        "ticket": ticket,
        "worktree": "/synthetic/repo",
        "status": "open",
        "createdAt": "2026-01-01T00:00:00+00:00",
        "driver": {"kind": "chat", "id": session, "since": since} if session else None,
        **fields,
    }


@pytest.fixture
def store(monkeypatch, tmp_path):
    """Answers for `trk work ls` and `trk work which`, and the commands that ran."""
    monkeypatch.setattr("core.constants.STATE_BASE_DIR", tmp_path / "state")
    answers = SimpleNamespace(ls=[], which=record("lf-folder"), calls=[])

    def run(command, **kwargs):
        if command[0] == "git":
            remote = command[3] == "remote"
            return SimpleNamespace(stdout="git@github.com:ExampleClient/app.git\n" if remote else "feature/ab-894\n")
        answers.calls.append(command)
        assert kwargs == {"capture_output": True, "text": True, "timeout": 1, "check": True}
        outcome = answers.ls if command == LS else answers.which
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(stdout=outcome if isinstance(outcome, str) else json.dumps(outcome))

    monkeypatch.setattr(wc.subprocess, "run", run)
    monkeypatch.setattr(wc, "record_ticket", record_ticket)
    monkeypatch.setenv("PATH", os.pathsep.join(["relative", "/abs"]))
    monkeypatch.setattr(wc.shutil, "which", lambda name, path: "/abs/" + name if path == "/abs" else None)
    return answers


ME = "claude:me"
LATER = "2026-02-02T00:00:00+00:00"


@pytest.mark.parametrize(
    "records, expected",
    [
        ([record("lf-a.1", ME)], "lf-a.1"),
        # The next Bead, in the same folder or another, whatever order the store lists them in.
        ([record("lf-b", ME, LATER), record("lf-a", ME)], "lf-b"),
        ([record("lf-a", ME), record("lf-b", ME, LATER, worktree="/synthetic/other")], "lf-b"),
        # A record nobody drives may be another session's, also in a folder used before.
        ([record("lf-a", ME), record("lf-b", createdAt=LATER)], "lf-a"),
        # Finished work keeps its label until the session edits for another ticket.
        ([record("lf-a", ME), record("lf-b", ME, LATER, status="merged", worktree="/synthetic/other")], "lf-b"),
        ([record("lf-a", ME, status="merged"), record("lf-b", ME, LATER, status="merged")], "lf-b"),
        # Another session's work names nothing here.
        ([record("lf-a", "claude:you", LATER), record("lf-c", "codex:me", LATER)], "lf-folder"),
        ([], "lf-folder"),
        # A local record has no ticket, so the folder's older Bead and branch are not a guess to make.
        ([record("lf-a", ME), record("local-1", ME, LATER, tracker="local", worktree="/synthetic/other")], ""),
    ],
)
def test_the_session_s_own_record_names_the_ticket(store, records, expected):
    store.ls = records
    assert record_ticket("claude-code", "me", "/synthetic/repo") == expected
    assert store.calls == ([LS, WHICH] if expected == "lf-folder" else [LS])


def closed(ticket):
    return record(ticket, status="merged")


@pytest.mark.parametrize(
    "then, expected",
    [
        # Closing a record clears its driver, and the Bead before it must not come back.
        ([closed("lf-a"), closed("lf-b")], "lf-b"),
        ([record("lf-a", ME, status="merged"), closed("lf-b")], "lf-b"),
        # It may be back on an earlier Bead that is still open, so neither is a guess to make.
        ([record("lf-a", ME), closed("lf-b")], ""),
        ([], "lf-b"),
        # The same work under another ticket.
        ([record("lf-b2", ME, LATER)], "lf-b2"),
        # The session edits for the earlier Bead again.
        ([record("lf-a", ME, "2026-03-03T00:00:00+00:00"), closed("lf-b")], "lf-a"),
        ([closed("lf-b"), record("lf-c", createdAt="2026-03-03T00:00:00+00:00")], "lf-b"),
    ],
)
def test_a_session_keeps_the_bead_it_drove_last_after_its_record_closes(store, then, expected):
    store.ls = [record("lf-a", ME), record("lf-b", ME, LATER)]
    assert record_ticket("claude-code", "me", "/synthetic/repo") == "lf-b"
    store.ls = then
    assert record_ticket("claude-code", "me", "/synthetic/repo") == expected
    # Nobody else inherits it.
    store.ls = []
    assert record_ticket("claude-code", "you", "/synthetic/repo") == "lf-folder"
    assert record_ticket("codex", "me", "/synthetic/repo") == "lf-folder"


@pytest.mark.parametrize("damage", ["not json", "[]", '{"driver": {"since": 7}}', None])
def test_a_damaged_or_unwritable_memory_never_stops_the_label(store, tmp_path, damage):
    store.ls = [record("lf-a", ME)]
    if damage is None:
        (tmp_path / "state").write_text("a file where the folder belongs")
    else:
        record_ticket("claude-code", "me", "/synthetic/repo")
        (kept,) = (tmp_path / "state" / "work").iterdir()
        kept.write_text(damage)
    assert record_ticket("claude-code", "me", "/synthetic/repo") == "lf-a"


def test_old_memories_are_removed(store, tmp_path):
    store.ls = [record("lf-a", ME), record("lf-b", "claude:you")]
    record_ticket("claude-code", "me", "/synthetic/repo")
    (old,) = (tmp_path / "state" / "work").iterdir()
    os.utime(old, (0, 0))
    record_ticket("claude-code", "you", "/synthetic/repo")
    assert not old.exists() and len(list((tmp_path / "state" / "work").iterdir())) == 1


def test_codex_sessions_match_their_own_driver_id(store):
    store.ls = [record("lf-a", "codex:me"), record("lf-b", ME, LATER)]
    assert record_ticket("codex", "me", "/synthetic/repo") == "lf-a"


PARENT = "codex:parent"


@pytest.mark.parametrize(
    "records, expected",
    [
        # The parent moved on from the folder it started in, and its subagent with it.
        ([record("lf-a", PARENT), record("lf-b", PARENT, LATER, worktree="/synthetic/other")], "lf-b"),
        # A subagent that edits under its own ID has its own record.
        ([record("lf-own", "codex:fixture-session"), record("lf-b", PARENT, LATER)], "lf-own"),
        ([record("local-1", PARENT, tracker="local")], None),
        ([], "lf-folder"),
    ],
)
def test_a_codex_subagent_takes_its_parent_s_bead(config, store, records, expected):
    store.ls = records
    data = payload()
    spans_of(data)[0]["attributes"].append({"key": "codex.parent_thread_id", "value": {"stringValue": "parent"}})
    assert attrs_of(spans_of(wc.enrich_payload(data, "client"))[0]).get("work.ticket") == expected


@pytest.mark.parametrize(
    "outcome",
    [
        "not json",
        {},
        [1, {"driver": 7}, {"driver": {"id": ME}, "status": "open"}],
        [record(["lf-a"], ME)],
        [record("lf-a", ME), record("lf-b", ME, since=3)],
        subprocess.CalledProcessError(1, "harness-core"),
        subprocess.TimeoutExpired("harness-core", 1),
    ],
)
def test_an_unreadable_store_gives_no_label_and_still_exports(config, store, outcome):
    store.ls = outcome
    data = payload("claude-code", cwd="")
    wc.register_session_cwd("claude-code", "fixture-session", "/synthetic/repo")
    if isinstance(outcome, list):
        outcome[:] = json.loads(json.dumps(outcome).replace(ME, "claude:fixture-session"))
    attrs = attrs_of(spans_of(wc.enrich_payload(data, "client"))[0])
    assert attrs["work.repo"] == "ExampleClient/app"
    assert "work.ticket" not in attrs
    assert store.calls == [LS]


@pytest.mark.parametrize(
    "outcome, expected",
    [
        (record("o/r#7", tracker="github"), "o/r#7"),
        (record("local-0a1b2c3d", tracker="local"), None),
        ("not json", None),
        ([], None),
        (subprocess.CalledProcessError(1, "harness-core"), None),
        (subprocess.TimeoutExpired("harness-core", 1), None),
    ],
)
def test_the_folder_record_is_the_fallback(store, outcome, expected):
    store.which = outcome
    assert record_ticket("claude-code", "me", "/synthetic/repo") == expected


def test_a_host_without_the_harness_falls_back_to_the_branch(config, store):
    store.ls = store.which = OSError("missing")
    assert attrs_of(spans_of(wc.enrich_payload(payload(), "client"))[0])["work.ticket"] == "AB-894"


def test_record_ticket_never_runs_a_relative_fallback(monkeypatch):
    monkeypatch.setenv("HOME", ".")
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(wc.subprocess, "run", lambda *a, **kw: pytest.fail(f"ran {a[0][0]}"))
    assert record_ticket("codex", "me", "/synthetic/repo") is None


def test_record_ticket_is_skipped_on_windows(monkeypatch):
    monkeypatch.setattr(wc.os, "name", "nt")
    monkeypatch.setattr(wc.subprocess, "run", lambda *a, **kw: pytest.fail("no lookup on Windows"))
    assert record_ticket("codex", "me", "C:\\repo") is None


def test_the_driven_bead_reaches_exported_spans(config, store):
    store.ls = [record("lf-kq30g.8", "codex:fixture-session")]
    attrs = attrs_of(spans_of(wc.enrich_payload(payload(), "client"))[0])
    assert attrs["work.ticket"] == "lf-kq30g.8"
    assert json.loads(attrs["metadata"])["work.ticket"] == "lf-kq30g.8"


@pytest.mark.parametrize(
    "folder, environment, expected",
    [
        ("day-manager", {}, "day-manager"),
        ("firstmate", {}, "firstmate"),
        ("va-firstmate", {}, "firstmate"),
        ("va-firstmate/notes", {}, "firstmate"),
        ("voxaero-watch", {}, "interactive"),
        ("day-manager", {"HARNESS_AGENT_ROLE": "reviewer"}, "reviewer"),
    ],
)
def test_bots_carry_their_role_and_no_ticket(config, store, monkeypatch, tmp_path, folder, environment, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    for k, v in environment.items():
        monkeypatch.setenv(k, v)
    store.ls = [record("lf-a", "codex:fixture-session")]
    data = payload(cwd=f"{tmp_path}/.orca/bots/{folder}")
    attrs = attrs_of(spans_of(wc.enrich_payload(data, "client"))[0])
    assert attrs["agent.role"] == expected
    assert "work.ticket" not in attrs
    assert store.calls == []


@pytest.mark.parametrize(
    "environment, expected",
    [
        ({}, "interactive"),
        ({"HARNESS_AGENT_ROLE": "invalid"}, "interactive"),
        ({"AUTOLOOP_TICKET_ID": "AB-1"}, "worker"),
        ({"HARNESS_TRACE_CONTEXT": "malformed"}, "worker"),
        ({"ORCA_TERMINAL_HANDLE": "structworker_1"}, "worker"),
        ({"ORCA_TERMINAL_HANDLE": "structworker_1", "HARNESS_AGENT_ROLE": "reviewer"}, "reviewer"),
        ({"ORCA_TERMINAL_HANDLE": "term_1"}, "interactive"),
        *[
            ({"HARNESS_AGENT_ROLE": r, "AUTOLOOP_TICKET_ID": "AB-1"}, r)
            for r in ("coordinator", "day-manager", "firstmate", "worker", "reviewer", "qa", "interactive")
        ],
    ],
)
def test_role_defaults(monkeypatch, environment, expected):
    for k, v in environment.items():
        monkeypatch.setenv(k, v)
    assert wc.work_attributes("codex", "personal", {})["agent.role"] == expected


@pytest.mark.parametrize(
    "context, expected", [(' {"runId":"run-1"}', "run-1"), ('{"runId":42}', None), ("[]", None), ("broken", None)]
)
def test_run_id(monkeypatch, context, expected):
    monkeypatch.setenv("HARNESS_TRACE_CONTEXT", context)
    assert wc.work_attributes("codex", "personal", {}).get("work.run_id") == expected
    monkeypatch.setenv("HARNESS_RUN_ID", "explicit")
    assert wc.work_attributes("codex", "personal", {})["work.run_id"] == "explicit"


def test_metadata_merge_all_spans(config, git, monkeypatch):
    monkeypatch.setenv("HARNESS_PR", "https://github.com/ExampleClient/app/pull/1")
    data = payload()
    spans_of(data)[0]["attributes"].append(
        {"key": "metadata", "value": {"stringValue": '{"nested":{"value":1},"work.ticket":"old"}'}}
    )
    # A lineage AGENT before the root has no cwd, but must receive its context.
    agent = common.build_span(
        "Agent", "AGENT", "3" * 16, "2" * 32, attrs={"session.id": "fixture-session"}, service_name="codex"
    )
    data["resourceSpans"][0]["scopeSpans"][0]["spans"].insert(0, spans_of(agent)[0])
    original = copy.deepcopy(data)
    enriched = wc.enrich_payload(data, "client")
    assert data == original
    for span in spans_of(enriched):
        attrs = attrs_of(span)
        assert attrs["work.client"] == "client"
        assert attrs["work.repo"] == "ExampleClient/app"
        assert attrs["work.ticket"] == "AB-894"
        assert attrs["agent.host"] == "test-host"
        assert attrs["gen_ai.provider.name"] == "openai"
        metadata = json.loads(attrs["metadata"])
        assert all(metadata[k] == v for k, v in attrs.items() if k.startswith(("work.", "agent.")))
        assert not any(k.startswith("gen_ai.") for k in metadata)
    assert json.loads(attrs_of(spans_of(enriched)[1])["metadata"])["nested"] == {"value": 1}


def test_claude_hook_cwd_survives_later_missing_payload(config, git, monkeypatch, tmp_path):
    from tracing.claude_code.hooks import adapter, handlers

    monkeypatch.setattr(adapter, "STATE_DIR", tmp_path)
    sent = []
    monkeypatch.setattr(common, "otlp_json_to_protobuf", lambda p: sent.append(p) or b"fixture")
    monkeypatch.setattr(common, "_post_otlp", lambda *args: True)
    handlers._handle_session_start({"session_id": "fixture-session", "cwd": "/synthetic/repo"})
    handlers._handle_user_prompt_submit({"session_id": "fixture-session", "prompt": "synthetic"})
    wc._SESSION_CWDS.clear()  # Simulate the next hook process reading persisted cwd.
    handlers._handle_notification({"session_id": "fixture-session", "message": "synthetic"})
    assert sent
    for span in spans_of(sent[0]):
        attrs = attrs_of(span)
        assert attrs["agent.harness"] == attrs["gen_ai.agent.name"] == "claude-code"
        assert attrs["gen_ai.provider.name"] == "anthropic"
        assert attrs["work.repo"] == "ExampleClient/app"
        assert attrs["work.client"] == "client"


def test_codex_rendered_and_fallback_spans(config, git, monkeypatch, tmp_path):
    from tracing.codex.hooks import delivery, handlers

    monkeypatch.setattr(delivery, "_STATE_DIR", tmp_path)
    sent = []
    monkeypatch.setattr(common, "otlp_json_to_protobuf", lambda p: sent.append(p) or b"fixture")
    monkeypatch.setattr(common, "_post_otlp", lambda *args: True)
    handlers._build_and_send_spans(
        "fixture-session",
        "turn-1",
        {"cwd": "/synthetic/repo", "user_prompt": "synthetic", "assistant_text": "synthetic"},
    )
    handlers._send_legacy_single_span("fixture-session", "turn-2", {"cwd": "/synthetic/repo"})
    assert len(sent) == 2
    for data in sent:
        for span in spans_of(data):
            attrs = attrs_of(span)
            assert attrs["agent.harness"] == attrs["gen_ai.agent.name"] == "codex"
            assert attrs["gen_ai.provider.name"] == "openai"
            assert attrs["work.repo"] == "ExampleClient/app"
            assert attrs["work.client"] == "client"


def test_unknown_values_omitted_and_other_harness_project_unchanged(monkeypatch):
    monkeypatch.setattr(wc.subprocess, "run", lambda *a, **kw: pytest.fail("unknown cwd must not run git"))
    attrs = wc.work_attributes("codex", "", {})
    assert not any(
        k in attrs for k in ("work.client", "work.repo", "work.branch", "work.ticket", "work.pr", "work.run_id")
    )
    assert all(isinstance(v, str) for v in attrs.values())
    assert common.resolve_backend(payload("other", cwd=""))["project_name"] == "other"
