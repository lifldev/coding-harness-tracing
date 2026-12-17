"""Fail-soft session work context shared by the hook exporters."""

import functools
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from core import constants

_SESSION_CWDS: dict = {}


def register_session_cwd(harness: str, session_id: str, cwd: str) -> None:
    if isinstance(cwd, str) and cwd:
        _SESSION_CWDS.setdefault((harness, session_id), cwd)


def parse_remote(remote: str) -> str:
    """Normalize network origin URLs to owner/name; ignore local remotes."""
    try:
        if "://" in remote:
            parsed = urlsplit(remote)
            if parsed.scheme not in ("http", "https", "ssh", "git") or not parsed.hostname:
                return ""
            path = parsed.path
        else:
            match = re.fullmatch(r"(?:[^/@:]+@)?[^/:]+:(.+)", remote)
            if not match:
                return ""
            path = match.group(1)
        path = path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        parts = path.split("/")
        return path if len(parts) == 2 and all(parts) else ""
    except ValueError:
        return ""


@functools.lru_cache(maxsize=1024)
def git_context(harness: str, session_id: str, cwd: str) -> dict:
    """Snapshot git facts once per session, including unsuccessful lookups."""
    if not cwd:
        return {}

    def git(*args: str) -> str:
        try:
            result = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=1, check=True)
            return result.stdout.strip()
        except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
            return ""

    repo = parse_remote(git("remote", "get-url", "origin"))
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
    facts = {key: value for key, value in (("work.repo", repo), ("work.branch", branch)) if value}
    ticket = "" if bot_folder(cwd) else record_ticket(harness, session_id, cwd)
    if ticket is not None:
        facts["work.ticket"] = ticket
    return facts


def bot_folder(cwd: str) -> str:
    """The name of the Orca bot that runs in this folder, if one does."""
    bots = os.path.join(os.path.expanduser("~"), ".orca", "bots", "")
    return cwd[len(bots) :].split("/")[0] if cwd.startswith(bots) else ""


def record_ticket(harness: str, session_id: str, cwd: str) -> Optional[str]:
    """The ticket of this session's work record, such as a bead ID.

    The record this session drove last comes before the checkout's own record: a session
    keeps its starting folder when it moves to its next ticket. An empty string means the
    ticket is unknown and must not be guessed; None means no record says anything.
    """
    # Work records exist only on POSIX hosts. Absolute PATH entries keep a checkout's
    # own directory from supplying the executable.
    if os.name == "nt":
        return None
    path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p))
    fallback = os.path.expanduser("~/.local/bin/harness-core")
    exe = shutil.which("harness-core", path=path) or (fallback if os.path.isabs(fallback) else "")
    if not exe:
        return None

    def work(*args: str):
        command = [exe, "trk", "work", *args, "--json"]
        return json.loads(subprocess.run(command, capture_output=True, text=True, timeout=1, check=True).stdout)

    try:
        record = driven_record(work("ls"), f"{harness.removesuffix('-code')}:{session_id}")
        if record:
            return "" if record["tracker"] == "local" else str_or_empty(record["ticket"])
    except OSError:
        return None
    except (subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        # The checkout's record may belong to this session's earlier ticket.
        return ""
    try:
        record = work("which", cwd)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    # Local records carry a synthetic per-branch ID, not a tracker ticket.
    if not isinstance(record, dict) or record.get("tracker") == "local":
        return None
    return str_or_empty(record.get("ticket")) or None


def str_or_empty(value) -> str:
    return value if isinstance(value, str) else ""


def driven_record(records: list, driver: str) -> Optional[dict]:
    """The record this driver edited for last, or a newer open one waiting in its folder."""
    if not isinstance(records, list):
        raise TypeError("work records must be a list")
    # Closing a record clears its driver. Without a memory of it, the session would take
    # the ticket before it again.
    seen = recall(driver)
    mine = [r for r in records if r["driver"] and r["driver"]["id"] == driver]
    last = max([*mine, *seen], key=lambda r: r["driver"]["since"], default=None)
    if not last:
        return None
    if last not in seen:
        remember(driver, last, seen)
    # A record gets its driver at the first edit, so the next ticket starts without one.
    waiting = [
        r
        for r in records
        if not r["driver"]
        and r["status"] not in ("merged", "abandoned")
        and not r.get("orcaSupervisedCoordinator")
        and r["worktree"] == last["worktree"]
        and r["createdAt"] > last["driver"]["since"]
    ]
    if waiting:
        return max(waiting, key=lambda r: r["createdAt"])
    if last not in mine and any(r["status"] not in ("merged", "abandoned") for r in mine):
        # Its last record closed while an earlier one is open: until the next edit renews
        # `since`, the session may be on either.
        return {**last, "ticket": ""}
    return last


MEMORY_SECONDS = 30 * 24 * 3600


def memory_file(driver: str) -> Path:
    return constants.STATE_BASE_DIR / "work" / f"{hashlib.sha256(driver.encode()).hexdigest()}.json"


def recall(driver: str) -> list:
    """The record this driver was last seen on, as a list of none or one."""
    try:
        seen = json.loads(memory_file(driver).read_text())
        fields = [seen["tracker"], seen["ticket"], seen["worktree"], seen["driver"]["since"]]
    except (OSError, ValueError, TypeError, KeyError):
        return []
    return [seen] if all(isinstance(f, str) for f in fields) else []


def remember(driver: str, record: dict, seen: list) -> None:
    kept = {k: record[k] for k in ("tracker", "ticket", "worktree")}
    kept["driver"] = {"since": record["driver"]["since"]}
    if kept in seen:
        return
    path = memory_file(driver)
    temporary = path.with_suffix(f".{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(kept))
        temporary.replace(path)
        for old in path.parent.iterdir():
            if old.stat().st_mtime < time.time() - MEMORY_SECONDS:
                old.unlink()
    except OSError:
        pass


def session_context(payload: dict) -> tuple:
    harness = ""
    session_id = ""
    cwd = ""
    for resource in payload.get("resourceSpans", []):
        for attr in resource.get("resource", {}).get("attributes", []):
            if attr.get("key") == "service.name":
                harness = attr.get("value", {}).get("stringValue", "")
        for scope in resource.get("scopeSpans", []):
            for span in scope.get("spans", []):
                attrs = {a["key"]: a.get("value", {}).get("stringValue", "") for a in span.get("attributes", [])}
                session_id = session_id or attrs.get("session.id", "")
                cwd = cwd or attrs.get("codex.cwd", "")
    cwd = _SESSION_CWDS.get((harness, session_id), cwd)
    return harness, session_id, cwd


def work_attributes(harness: str, project: str, facts: dict, cwd: str = "") -> dict:
    attrs = {**facts, "work.client": project, "agent.harness": harness}
    trace_context = os.environ.get("HARNESS_TRACE_CONTEXT", "")
    try:
        context = json.loads(trace_context) if trace_context else {}
        run_id = context.get("runId", "") if isinstance(context, dict) else ""
    except (ValueError, TypeError):
        run_id = ""
    ticket = os.environ.get("HARNESS_TICKET") or os.environ.get("AUTOLOOP_TICKET_ID") or facts.get("work.ticket", "")
    if not ticket and "work.ticket" not in facts:
        match = re.search(r"[A-Za-z]{2,10}-\d+", facts.get("work.branch", ""))
        ticket = match.group().upper() if match else ""
    role = os.environ.get("HARNESS_AGENT_ROLE", "")
    if role not in {"coordinator", "day-manager", "firstmate", "worker", "reviewer", "qa", "interactive"}:
        bot = bot_folder(cwd)
        if bot == "day-manager":
            role = bot
        elif bot.split("-")[-1] == "firstmate":
            role = "firstmate"
        elif (
            os.environ.get("AUTOLOOP_TICKET_ID")
            or trace_context
            # Orca passes no environment to a dispatched worker; only its terminal's name tells.
            or os.environ.get("ORCA_TERMINAL_HANDLE", "").startswith("structworker_")
        ):
            role = "worker"
        else:
            role = "interactive"
    try:
        host = socket.gethostname().split(".")[0]
    except OSError:
        host = ""
    attrs.update(
        {
            "work.ticket": ticket,
            "work.pr": os.environ.get("HARNESS_PR", ""),
            "work.run_id": os.environ.get("HARNESS_RUN_ID") or run_id,
            "agent.role": role,
            "agent.host": host,
            "gen_ai.agent.name": harness,
            "gen_ai.provider.name": {"claude-code": "anthropic", "codex": "openai", "grok": "xai"}.get(harness, ""),
        }
    )
    return {key: value for key, value in attrs.items() if isinstance(value, str) and value}


def enrich_payload(payload: dict, project: str) -> dict:
    harness, session_id, cwd = session_context(payload)
    context = work_attributes(harness, project, git_context(harness, session_id, cwd), cwd)
    metadata_context = {k: v for k, v in context.items() if not k.startswith("gen_ai.")}

    def enrich(span: dict) -> dict:
        attrs = list(span.get("attributes", []))
        metadata = {}
        for attr in attrs:
            if attr.get("key") == "metadata":
                try:
                    value = json.loads(attr.get("value", {}).get("stringValue", ""))
                    if isinstance(value, dict):
                        metadata.update(value)
                except (ValueError, TypeError):
                    pass
        metadata.update(metadata_context)
        values = {**context, "metadata": json.dumps(metadata)}
        attrs = [a for a in attrs if a.get("key") not in values]
        attrs.extend({"key": k, "value": {"stringValue": v}} for k, v in values.items())
        return {**span, "attributes": attrs}

    return {
        **payload,
        "resourceSpans": [
            {
                **rs,
                "scopeSpans": [
                    {**ss, "spans": [enrich(span) for span in ss.get("spans", [])]} for ss in rs.get("scopeSpans", [])
                ],
            }
            for rs in payload.get("resourceSpans", [])
        ],
    }
