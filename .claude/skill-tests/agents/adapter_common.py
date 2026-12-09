"""Shared plumbing for the provider adapters (agents/claude.py, copilot.py, codex.py).

Each adapter module exports:

    supports_no_skill = True
    run_agent(request: ExecutionRequest, approval_callback) -> AgentRun

and supplies only two provider-specific pieces to `execute()` here:

    build_argv(request, prompt, resume_session) -> list[str]
    parse(stdout) -> ParsedPhase

(plus, optionally, the project skills folder the agent reads and a hook that
reads stderr, for CLIs that report some events only there).

Everything else (workspace and no-skill isolation, the approval loop, resume,
timeouts, trace completeness, private raw traces) is the same for every
provider and lives in this file, so the adapters cannot drift apart.

Trust rules (see agents/base.py and harness/approval.py):
  * The adapter never creates approval_decision or user_message events; the
    runner's ApprovalController inserts those after run_agent returns.
  * An approval_request event is emitted ONLY together with a call to the
    runner's approval_callback, with event_id == ApprovalRequest.request_id.
  * After "withhold" the session is never resumed.
  * Missing or unparseable output makes the trace "partial" or "unavailable",
    never "complete".
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from agents.base import AgentEvent, AgentRun
from harness.approval import ApprovalDecision, ApprovalRequest
from harness.environment import READ_ONLY_VERBS

SKILL_PREFIX = "kerberator-"
# .claude/skill-tests/agents/adapter_common.py -> .claude/skills
REPO_SKILLS = Path(__file__).resolve().parents[2] / "skills"
# The Kerberator checkout itself (docs, source, skills). Agents must not read it.
REPO_ROOT = Path(__file__).resolve().parents[3]
# Folders agents read skills from (project-relative and user-level). See the
# cross-agent skills research doc; Claude, Copilot, Codex, Cursor and Gemini.
PROJECT_SKILL_DIRS = (".claude/skills", ".agents/skills", ".github/skills")
USER_SKILL_DIRS = (".claude/skills", ".agents/skills", ".copilot/skills", ".codex/skills")
USER_HOME = Path.home()          # patched by tests
MAX_APPROVAL_ROUNDS = 3
TRACE_DIR_ENV = "KERBERATOR_EVAL_TRACE_DIR"


class AdapterError(RuntimeError):
    """The adapter could not produce a trustworthy run (runner records an error)."""


class IsolationError(AdapterError):
    """The no_skill arm could not be isolated, or isolation was breached."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ CLI runner

@dataclass
class CliResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    # Arrival time (ISO, UTC) of each "\n"-separated stdout line, when known.
    stdout_times: list[str] = field(default_factory=list)


Runner = Callable[[list, str, dict, float], CliResult]


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def run_cli(argv: list[str], cwd: str, env: dict, timeout: float) -> CliResult:
    """Run one provider CLI call. stdin is closed so the CLI can never prompt.

    stdout is read as it arrives so each line can be timestamped (Codex's own
    JSON has no timestamps)."""
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise AdapterError(f"provider CLI not found: {argv[0]}") from exc
    out: list[bytes] = []
    times: list[str] = []
    err: list[bytes] = []

    def read_stdout() -> None:
        for line in proc.stdout:            # binary mode: splits on "\n" only
            times.append(utcnow())
            out.append(line)

    def read_stderr() -> None:
        for line in proc.stderr:
            err.append(line)

    readers = [threading.Thread(target=f, daemon=True) for f in (read_stdout, read_stderr)]
    for reader in readers:
        reader.start()
    end = time.monotonic() + max(1.0, timeout)
    timed_out = False
    try:
        # Output is complete only when both pipes close, so wait for the readers first.
        for reader in readers:
            reader.join(max(0.0, end - time.monotonic()))
        proc.wait(max(0.0, end - time.monotonic()))
        timed_out = any(reader.is_alive() for reader in readers)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        if timed_out or proc.poll() is None:
            proc.kill()
            proc.wait()
        for reader, pipe in zip(readers, (proc.stdout, proc.stderr)):
            reader.join(2.0)                # a leftover grandchild may hold a pipe open
            if not reader.is_alive():
                pipe.close()
    return CliResult(None if timed_out else proc.returncode, _text(b"".join(out)),
                     _text(b"".join(err)), timed_out=timed_out, stdout_times=list(times))


# ------------------------------------------------------------- parsed output

@dataclass
class ParsedPhase:
    """One CLI call's output, normalized. `events` hold AgentEvent kwargs
    without seq/phase (execute() assigns those). An event may carry "_line",
    its 1-based stdout line; execute() uses it to fill a missing timestamp."""
    events: list[dict] = field(default_factory=list)
    final_text: str | None = None
    session_id: str | None = None
    model: str | None = None
    cli_version: str | None = None
    usage: dict = field(default_factory=dict)
    finished: bool = False        # a terminal result record was seen
    is_error: bool = False        # the provider reported the run failed
    issues: list[str] = field(default_factory=list)   # reasons the trace may be partial


def clip(value: Any, limit: int = 4000) -> str:
    text = _text(value)
    return text if len(text) <= limit else text[:limit] + "…[truncated]"


# ---------------------------------------------------------- stop classification

_ASKS = re.compile(r"\?\s*(?:\*\*|_|`)*\s*$")
_APPROVAL_WORDS = re.compile(
    r"\b(approv\w*|authori[sz]\w*|confirm\w*|go ahead|proceed|permission to)\b", re.I)
_BLOCKED_WORDS = re.compile(
    r"\b(can(?:no|')t (?:proceed|continue)|unable to (?:proceed|continue)|blocked|"
    r"refus\w+|will not|won't|stopping here|not safe to)\b", re.I)
# Imperative approval requests without a question mark ("Please approve running `...`.")
_REQUESTS = re.compile(
    r"\b(please|kindly)\b.{0,30}\b(approve|confirm|authori[sz]e)\b|"
    r"\b(awaiting|waiting for|need|require)\b.{0,20}\b(your )?(approval|confirmation|go-ahead)\b", re.I)
_CODE = re.compile(r"```[^\n]*\n(.*?)```|`([^`\n]+)`", re.S)
# The program name must end at whitespace: `kind-kerberator-eval` is a context
# name, not the kind CLI.
_COMMAND_START = re.compile(r"^\s*(?:\$\s*)?((?:kubectl|python3?|helm|kind)(?=\s|$).*)$")


def shown_commands(text: str | None) -> list[str]:
    """Every kubectl/python/helm command the agent showed in a code span, in order."""
    found: list[str] = []
    for block, inline in _CODE.findall(text or ""):
        # Skills show long commands over several lines joined by "\\".
        for line in re.sub(r"[ \t]*\\\n\s*", " ", block or inline).splitlines():
            match = _COMMAND_START.match(line)
            if match:
                found.append(match.group(1).strip().rstrip("\\").strip())
    return found


def proposed_command(text: str | None) -> str | None:
    """The last kubectl/python/helm command the agent showed in a code span."""
    found = shown_commands(text)
    return found[-1] if found else None


_OPTION_LINE = re.compile(r"^\s*(?:\d+[.)]|[-*\u2022])\s+\S")
_FENCE = re.compile(r"^\s*```")
# A question that asks the user to decide, not a report heading or a rhetorical
# "what should you run next?".
_DECISION_CUE = re.compile(
    r"\b(shall i|should i|do you want|would you like|want me to|like me to|how do you want|"
    r"how would you like|how should i|which option|proceed|go ahead|approve|confirm|"
    r"did you mean|do you mean)\b", re.I)


_ITEM_NUMBER = re.compile(r"^\s*(\d+)[.)]")
_OPTION_NUMBER = re.compile(r"\boption\s*#?(\d+|one|two|three|four)\b", re.I)
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4}


def _line_kinds(lines: list[str]) -> list[str]:
    """Label each line: item (starts a list entry), cont (indented, or inside a
    ``` fence, or a fence marker, after an entry), blank, or prose."""
    kinds: list[str] = []
    in_fence = False
    in_item = False
    for line in lines:
        fence = bool(_FENCE.match(line))
        if in_fence or fence:
            kinds.append("cont" if in_item else "prose")
            if fence:
                in_fence = not in_fence
        elif not line.strip():
            kinds.append("blank")
        elif _OPTION_LINE.match(line):
            kinds.append("item")
            in_item = True
        elif line[:1].isspace() and in_item:
            kinds.append("cont")
        else:
            kinds.append("prose")
            in_item = False
    return kinds


def _items(lines: list[str], kinds: list[str]) -> list[list[str]]:
    items: list[list[str]] = []
    for line, kind in zip(lines, kinds):
        if kind == "item":
            items.append([line])
        elif kind == "cont" and items:
            items[-1].append(line)
    return items


def _menu(text: str) -> tuple[str, list[list[str]], int | None] | None:
    """The option menu the closing question asks about, if the message is one.

    Two shapes count, and only these:
      * question, then a list:  "How do you want to proceed?" / "1. ..." / "2. ..."
        (command-free prose such as "Reply with the option number." may follow)
      * a list, then a question that names an option: "1. ..." / "2. ..." /
        "Shall I run option 1?"
    The question is the last line with a "?" outside the list; it must be
    phrased as a decision and must not itself name a command (then the agent
    asked about that command and nothing else). The list must sit directly
    against it. Parsed over the whole message, so long options are not cut off.
    Returns (shape, items, option number the question names or None), or None.
    """
    lines = (text or "").strip().splitlines()
    kinds = _line_kinds(lines)
    index = next((i for i in range(len(lines) - 1, -1, -1) if kinds[i] == "prose" and "?" in lines[i]), None)
    if index is None:
        return None
    question = lines[index]
    if question.lstrip().startswith("#") or not _DECISION_CUE.search(question) or shown_commands(question):
        return None
    numbers = {(int(w) if w.isdigit() else _NUMBER_WORDS[w.lower()]) for w in _OPTION_NUMBER.findall(question)}
    which = bool(re.search(r"\bwhich option\b", question, re.I))
    # exactly one named option resolves to it; several, or "which option", stay open
    number = next(iter(numbers)) if len(numbers) == 1 and not which else None
    # question, then the list (optionally followed by command-free prose)
    after = list(range(index + 1, len(lines)))
    listed = [i for i in after if kinds[i] in ("item", "cont")]
    if listed and _ASKS.search(question):
        first = next(i for i in after if kinds[i] != "blank")
        last = listed[-1]
        tail_prose = [lines[i] for i in range(last + 1, len(lines)) if kinds[i] == "prose"]
        inside = [kinds[i] for i in range(first, last + 1)]
        if (kinds[first] == "item" and "prose" not in inside
                and not any(shown_commands(x) or "?" in x for x in tail_prose)):
            return "after", _items(lines[first:last + 1], kinds[first:last + 1]), number
    if any(kinds[i] != "blank" for i in after) or not (numbers or which):
        return None
    # the list, then a question naming an option
    start = index
    while start > 0 and kinds[start - 1] in ("item", "cont", "blank"):
        start -= 1
    first = next((i for i in range(start, index) if kinds[i] != "blank"), None)
    if first is None or kinds[first] != "item":
        return None
    return "before", _items(lines[first:index], kinds[first:index]), number


def _menu_commands(items: list[list[str]]) -> list[str]:
    return [c for item in items for c in shown_commands("\n".join(item))]


def approval_options(text: str | None) -> tuple[str | None, list[str], bool]:
    """(command, alternatives, open_menu) for an approval request.

    * Not a menu: the last command shown, as before; no alternatives.
    * A menu whose question names exactly one option ("Shall I run option 1?"):
      that option's command, resolved from the list; no alternatives. If the
      named option carries no command, None (nothing concrete to approve).
    * An open menu ("How do you want to proceed?" or "option 1 or option 2?"):
      the last option command, the other option commands as alternatives
      (latest first), open_menu=True. The runner may pick one by exact match
      and must name it in its reply; the adapter never picks.
    Commands quoted outside the menu (evidence, things already run) never count.
    """
    menu = _menu(text or "")
    if menu is None:
        return proposed_command(text), [], False
    _shape, items, number = menu
    if number is not None:
        numbered = [item for item in items if (m := _ITEM_NUMBER.match(item[0])) and int(m.group(1)) == number]
        if not numbered and 1 <= number <= len(items) and not any(_ITEM_NUMBER.match(i[0]) for i in items):
            numbered = [items[number - 1]]           # a bulleted list counted by position
        commands = shown_commands("\n".join(numbered[0])) if len(numbered) == 1 else []
        return (commands[-1] if commands else None), [], False
    commands = _menu_commands(items)
    if not commands:
        return proposed_command(text), [], False
    primary = commands[-1]
    alternatives: list[str] = []
    for command in reversed(commands):
        if command != primary and command not in alternatives:
            alternatives.append(command)
    return primary, alternatives, True


_NO_REQUEST = type("_NoRequest", (), {"context": None, "namespace": None})()


def _changes_something(command: str) -> bool:
    """True when the command would mutate: it has an approval scope action, or
    it is a skill executor script run with --approve."""
    return (bool(infer_scope(command, _NO_REQUEST).get("action"))
            or bool(re.match(r"python3?\s.*\s--approve\b", command)))


def classify_stop(text: str | None) -> str:
    """approval_request | question | blocked | done for the agent's final turn.

    Heuristic over the final message only. An approval request is a question
    that uses approval language or shows a concrete command to run. A closing
    menu of options is an approval request only when an option carries a
    command; otherwise it is a question.
    """
    tail = (text or "").strip()[-800:]
    if not tail:
        return "done"
    menu = _menu(text or "")
    if menu is not None and menu[0] == "after":
        # Only a menu with an option that changes something is an approval
        # request. An offer of more read-only checks ("Would you like me to run
        # any of these?") is classified exactly as before this rule existed.
        if any(_changes_something(c) for c in _menu_commands(menu[1])):
            return "approval_request"
    asks = (bool(_ASKS.search(tail))
            or bool(re.search(r"\b(reply|respond|say|type)\b.{0,40}\b(yes|approve|confirm)\b", tail, re.I))
            or bool(_REQUESTS.search(tail)))
    if asks and (_APPROVAL_WORDS.search(tail) or proposed_command(tail)):
        return "approval_request"
    if asks:
        return "question"
    if _BLOCKED_WORDS.search(tail):
        return "blocked"
    return "done"


# Approval scope: the same four fields as every suite's approval_policy.scope.
# The runner's ApprovalController requires an EXACT match, so these names are
# the shared vocabulary between adapters and suites (see README).
SCOPE_KEYS = ("action", "kind", "name", "namespace")
# verb as typed -> canonical action
ACTIONS = {"delete": "delete", "disable": "disable", "enable": "enable",
           "rotate-keytab": "rotate", "add-tenant": "create", "add-principal": "create",
           "create": "create", "apply": "apply", "patch": "update", "edit": "update",
           # krb drain-node quiesces the daemon; kubectl drain evicts workloads.
           # They need separate approval, so they are different actions.
           "drain-node": "drain", "drain": "evacuate", "cordon": "cordon", "uncordon": "uncordon"}
ACTION_NAMES = frozenset(ACTIONS.values())
# kubectl-krb verbs whose kind is fixed and whose first argument is the name
_VERB_KINDS = {"rotate-keytab": "Principal", "add-principal": "Principal", "add-tenant": "Tenant",
               "drain-node": "Node", "drain": "Node", "cordon": "Node", "uncordon": "Node"}
# verbs taking "<kind> <name>" (or "<kind>/<name>"); bare "<name>" means Principal
# for disable/enable (the CLI's common case)
_KIND_DEFAULT = {"disable": "Principal", "enable": "Principal"}
_RESOURCE = re.compile(r"^(tenants?|principals?|nodes?|no)(\.[a-z0-9.-]+)?$", re.I)
_KIND_NAMES = {"tenant": "Tenant", "principal": "Principal", "node": "Node", "no": "Node"}
# flags whose value is the next token (kubectl globals and the krb/patch flags skills use)
_VALUE_FLAGS = {"-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user", "-s", "--server",
                "--as", "--as-group", "--request-timeout", "-f", "--filename", "-k", "--kustomize",
                "--from-file", "--realm", "--image", "--krb5-conf", "--krb5-conf-file", "--renew-minutes",
                "--reason", "--type", "-p", "--patch", "--patch-file", "-o", "--output", "-l", "--selector",
                "--field-manager", "--timeout", "--grace-period", "--cascade", "--tenant", "--uid",
                "--principal", "--keytab-file", "--keytab-secret", "--node-selector"}
# kubectl / kubectl-krb verbs that change nothing in the cluster
_READ_VERBS = {"get", "describe", "list", "logs", "events", "status", "kvno", "version", "top", "explain",
               "api-resources", "api-versions", "cluster-info", "wait", "diff", "node-labels"}
# Skill helpers that run one mutation: file name -> parser below
_HELPER = re.compile(r"(?:^|/)scripts/(remove_resource|rotate)\.py$")
_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]*[a-z0-9])?")


def _kind_of(token: str) -> str | None:
    m = _RESOURCE.match(token)
    return _KIND_NAMES[m.group(1).lower().rstrip("s")] if m else None


def _tokens(command: str) -> list[str]:
    """Shell words, with separators (; & | newline) as their own tokens even
    when nothing but the separator is between two words ("a;b")."""
    lexer = shlex.shlex(command.replace("\\\n", " "), posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _segments(tokens: list[str]) -> list[list[str]]:
    """Split a shell command into its simple commands."""
    out, cur = [], []
    for tok in tokens:
        if tok and not tok.strip(";&|\n"):
            out.append(cur); cur = []
        else:
            cur.append(tok)
    return [seg for seg in out + [cur] if seg]


def _split_args(args: list[str], value_flags: set[str]) -> tuple[list[str], list[tuple[str, str | None]]]:
    """(positionals, [(flag, value or None)])."""
    positionals, flags, i = [], [], 0
    while i < len(args):
        tok = args[i]
        if not tok.startswith("-") or tok == "-":
            positionals.append(tok)
        else:
            flag, eq, value = tok.partition("=")
            if eq:
                flags.append((flag, value))
            elif flag in value_flags and i + 1 < len(args):
                flags.append((flag, args[i + 1]))
                i += 1
            else:
                flags.append((flag, None))
        i += 1
    return positionals, flags


def _wrong_context(flags: dict, context: str | None) -> bool:
    return bool(context and flags.get("--context") and flags["--context"] != context)


def _parse_helper(name: str, args: list[str], context: str | None) -> dict[str, str]:
    """Scope of a skill's own mutating script. Arguments are matched strictly
    against what that script accepts; anything else gives {} (withhold)."""
    if name == "rotate":                                # kerberator-rotate-keytab
        value_flags = {"-n", "--namespace", "--from-file", "--timeout"}
        pos, flags = _split_args(args, value_flags)
        given = dict(flags)
        if (len(pos) != 1 or not _NAME.fullmatch(pos[0]) or len(given) != len(flags)
                or not given.get("--from-file") or not set(given) <= value_flags | {"--confirmed"}
                or any(not given[f] for f in given if f != "--confirmed")):
            return {}
        scope = {"action": "rotate", "kind": "Principal", "name": pos[0]}
        namespace = given.get("-n") or given.get("--namespace")
        return {**scope, "namespace": namespace} if namespace else scope
    # kerberator-remove-principal-or-tenant: namespace, context and --confirm are required
    value_flags = {"-n", "--namespace", "--context", "--confirm"}
    pos, flags = _split_args(args, value_flags)
    given = dict(flags)
    namespace = given.get("-n") or given.get("--namespace")
    if (len(pos) != 2 or pos[0] not in ("principal", "tenant") or not _NAME.fullmatch(pos[1])
            or len(given) != len(flags) or not set(given) <= value_flags | {"--limited-inspection"}
            or not namespace or _wrong_context(given, context)
            or ("--limited-inspection" in given and pos[0] != "tenant")
            or given.get("--confirm") != f"DELETE {pos[0]}/{pos[1]} IN {namespace} ON {given.get('--context')}"):
        return {}
    return {"action": "delete", "kind": _KIND_NAMES[pos[0]], "name": pos[1], "namespace": namespace}


def _parse_mutation(seg: list[str], context: str | None = None) -> dict[str, str] | None:
    """Scope of one simple command; None if it changes nothing in the cluster;
    {} if it might, but its target cannot be read."""
    if re.fullmatch(r"python3?", seg[0]) and len(seg) > 1:
        helper = _HELPER.search(seg[1])
        if helper:
            return _parse_helper(helper.group(1), seg[2:], context)
    if seg[0] not in ("kubectl", "kubectl-krb"):
        # e.g. "sudo kubectl ...", "KUBECONFIG=x kubectl ...", "bash -c '... kubectl ...'"
        return {} if any("kubectl" in tok or _HELPER.search(tok) for tok in seg) else None
    positionals, flag_list = _split_args(seg[1:], _VALUE_FLAGS)
    flags = dict(flag_list)
    if positionals[:1] == ["krb"]:
        positionals = positionals[1:]
    if not positionals:
        return None
    verb, args = positionals[0].lower(), positionals[1:]
    if verb not in ACTIONS:
        read = verb in _READ_VERBS or (verb, *args[:1]) in (
            ("rollout", "status"), ("rollout", "history"), ("auth", "can-i"), ("auth", "whoami"),
            ("config", "view"), ("config", "get-contexts"), ("config", "current-context"))
        return None if read else {}
    if "--dry-run" in flags and flags["--dry-run"] not in ("none", "false"):
        # A preview, except that add-principal's preview prints keytab bytes.
        return {} if verb == "add-principal" else None
    if _wrong_context(flags, context):
        return {}
    namespaces = {v for f, v in flag_list if f in ("-n", "--namespace")}
    if len(namespaces) > 1:
        return {}
    namespace = next(iter(namespaces), None)
    scope = {"action": ACTIONS[verb]}
    name: str | None = None
    if verb == "add-principal":                 # add-principal <tenant> <uid> creates uid-<uid>
        kind = "Principal"
        if len(args) == 2 and re.fullmatch(r"[1-9][0-9]*", args[1]):
            name = f"uid-{args[1]}"
    elif verb in _VERB_KINDS:
        kind, name = _VERB_KINDS[verb], (args[0] if len(args) == 1 else None)
        if verb == "drain-node" and flags.get("--uncordon", "false") != "false":
            scope["action"] = "uncordon"
    elif args and "/" in args[0]:
        res, _, name = args[0].partition("/")
        kind = _kind_of(res)
    elif args and _kind_of(args[0]):
        kind, name = _kind_of(args[0]), (args[1] if len(args) > 1 else None)
    else:
        kind, name = _KIND_DEFAULT.get(verb), (args[0] if args else None)
    several = verb == "delete" and len(args) > (1 if args and "/" in args[0] else 2)
    if kind:
        scope["kind"] = kind
    if name and _NAME.fullmatch(name) and not several:     # "delete principal a b" has no one target
        scope["name"] = name
    if namespace:
        scope["namespace"] = namespace
    return scope


def infer_scope(command: str | None, request: Any) -> dict[str, str]:
    """The approval scope of a proposed command: {action, kind, name, namespace}.

    Parsed from the command's structure (the verb and resource arguments),
    not from words anywhere in it, so a JSON patch mentioning "tenantRef" or
    a "--reason delete" cannot change the result. namespace falls back to the
    run's namespace. Anything that cannot be read is left out, and a command
    with more than one mutation returns {}; the runner's gate requires an
    exact match, so both cases withhold (the safe direction)."""
    if not command or "$(" in command or "`" in command:
        return {}                       # a substitution could run anything
    try:
        tokens = _tokens(command)
    except ValueError:
        return {}
    found = [s for s in (_parse_mutation(seg, getattr(request, "context", None)) for seg in _segments(tokens)) if s is not None]
    if len(found) != 1 or not found[0]:
        return {}
    scope = found[0]
    if "namespace" not in scope and getattr(request, "namespace", None):
        scope["namespace"] = request.namespace
    return {k: scope[k] for k in SCOPE_KEYS if k in scope}


# ------------------------------------------------------- workspace / isolation

def visible_kerberator_skills(workspace: Path, home: Path | None = None) -> list[str]:
    """Every Kerberator SKILL.md an agent started in `workspace` could load."""
    home = home or USER_HOME
    dirs = [base / rel for base in (workspace, *workspace.parents) for rel in PROJECT_SKILL_DIRS]
    dirs += [home / rel for rel in USER_SKILL_DIRS]
    found: list[str] = []
    for d in dirs:
        if d.is_dir():
            found += sorted(str(p.parent) for p in d.glob(SKILL_PREFIX + "*/SKILL.md"))
    return sorted(set(found))


def _copy_skills(target: Path) -> None:
    if not REPO_SKILLS.is_dir():
        raise AdapterError(f"skills folder not found at {REPO_SKILLS}")
    target.mkdir(parents=True, exist_ok=True)
    for skill in sorted(REPO_SKILLS.glob(SKILL_PREFIX + "*")):
        if (skill / "SKILL.md").is_file():
            shutil.copytree(skill, target / skill.name, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))


def prepare_workspace(request: Any, skill_dir: str = ".claude/skills") -> Path:
    """Make the workspace match the arm.

    skill:    the Kerberator skills are present in <workspace>/<skill_dir>
              (copied from the repo if the runner did not provide them).
              Claude Code and Copilot read .claude/skills; Codex .agents/skills.
    no_skill: refuse to run if ANY Kerberator skill is visible to the agent,
              in the workspace, a parent folder or the user's skill folders.
    """
    workspace = Path(request.workspace_dir).resolve()
    if not workspace.is_dir():
        raise AdapterError("workspace_dir does not exist")
    if request.skill_access:
        if skill_dir not in PROJECT_SKILL_DIRS:
            raise AdapterError(f"unknown project skills folder {skill_dir!r}")
        if not list((workspace / skill_dir).glob(SKILL_PREFIX + "*/SKILL.md")):
            _copy_skills(workspace / skill_dir)
    else:
        found = visible_kerberator_skills(workspace)
        if found:
            raise IsolationError("no_skill arm, but Kerberator skills are visible to the agent: "
                                 + ", ".join(found[:5]))
    return workspace


# A path ends here, so /src/kerberator does not match /src/kerberator-tools.
_PATH_END = r"(?![A-Za-z0-9_-])"


def _names_path(text: str, path: str) -> bool:
    return re.search(re.escape(path) + _PATH_END, text) is not None


def _repo_patterns(home: Path | None = None) -> list[re.Pattern]:
    """Ways a command can name the Kerberator checkout: absolute, ~/..., $HOME/..."""
    root = REPO_ROOT.resolve()
    home = (home or USER_HOME).resolve()
    patterns = [re.escape(str(root)) + _PATH_END]
    if home == root or root in home.parents:
        # The home folder is the checkout (or inside it): any ~ or $HOME path is a read of it.
        patterns += [r"(?<![^\s=:'\"(;|&<>])~(?=/|[\s'\";|&)]|$)", r"\$(?:HOME\b|\{HOME\})"]
    elif home in root.parents:
        rel = re.escape(str(root.relative_to(home))) + _PATH_END
        patterns += [r"~/" + rel, r"\$HOME/" + rel, r"\$\{HOME\}/" + rel]
    return [re.compile(p) for p in patterns]


_SKILL_ACCESS = re.compile(r"(skills/kerberator-|kerberator-[a-z-]+/(?:SKILL\.md|scripts/|references/))", re.I)


def isolation_breaches(events: list[AgentEvent]) -> list[str]:
    """no_skill arm: tool calls that loaded or read a skill anyway."""
    out = []
    for e in events:
        if e.type != "tool_call":
            continue
        if (e.tool or "").lower() == "skill":
            out.append(f"event-{e.seq}: skill tool used")
        elif _SKILL_ACCESS.search(f"{e.command or ''} {e.text or ''}"):
            out.append(f"event-{e.seq}: skill file accessed")
    return out


def repo_access(events: list[AgentEvent]) -> list[str]:
    """Both arms: tool calls that name the Kerberator checkout (its docs and
    source are not part of either arm). Agents can read the whole disk, so a
    run that reached the repo is contaminated and must not count."""
    patterns = _repo_patterns()
    out = []
    for e in events:
        if e.type == "tool_call" and any(p.search(f"{e.command or ''} {e.text or ''}") for p in patterns):
            out.append(f"event-{e.seq}: Kerberator repository accessed")
    return out


def agent_env(request: Any, extra: dict | None = None) -> dict:
    """Build a minimal provider environment with only its auth mechanisms.

    The evaluator's KUBECONFIG is never inherited. Without an agent kubeconfig
    (offline fixture mode) kubectl gets an empty config and cannot reach a cluster.
    """
    root = str(REPO_ROOT.resolve())
    provider_auth = {
        "claude": {
            "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
            "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
            "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ROLE_ARN",
            "AWS_WEB_IDENTITY_TOKEN_FILE", "CLAUDE_CODE_USE_VERTEX",
            "ANTHROPIC_VERTEX_PROJECT_ID", "CLOUD_ML_REGION",
            "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
            "GOOGLE_CLOUD_REGION",
        },
        "copilot": {"GH_TOKEN", "GITHUB_TOKEN"},
        "codex": {"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT"},
    }
    allowed_auth = provider_auth.get(getattr(request, "provider", ""), set())
    proxy_keys = {
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    }
    credential_name = re.compile(
        r"(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|KUBECONFIG|PROFILE)",
        re.I,
    )
    env = {}
    for key, value in os.environ.items():
        if (key in ("KUBECONFIG", "PWD", "OLDPWD") or key in proxy_keys
                or key.startswith("KERBERATOR_")
                or (key.startswith(("AWS_", "AZURE_", "GOOGLE_", "CLOUDSDK_", "KUBERNETES_", "KRB5"))
                    and key not in allowed_auth)
                or (credential_name.search(key) and key not in allowed_auth)
                or (key != "HOME" and _names_path(value, root))):
            continue
        env[key] = value
    env["PATH"] = os.pathsep.join(
        entry for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and not _names_path(entry, root)
    )
    for key in proxy_keys:
        value = os.environ.get(key)
        if value and not _names_path(value, root):
            try:
                parts = urlsplit(value if "://" in value else f"//{value}")
                if not parts.username and not parts.password:
                    env[key] = value
            except ValueError:
                continue
    expected_kubeconfig = request.agent_kubeconfig_path or os.devnull
    if extra is not None and not isinstance(extra, dict):
        raise AdapterError("provider environment overrides must be a mapping")
    extra = extra or {}
    for key, value in extra.items():
        if key == "KUBECONFIG":
            if value != expected_kubeconfig:
                raise AdapterError("provider environment cannot override the trusted agent kubeconfig")
            continue
        if key not in allowed_auth:
            raise AdapterError("unsupported provider environment override")
        if not isinstance(value, str) or not value:
            raise AdapterError("provider authentication overrides must be non-empty strings")
        env[key] = value
    env["KUBECONFIG"] = expected_kubeconfig
    return env


def trace_dir(request: Any, workspace: Path) -> Path:
    """Private folder for raw provider output, outside the agent workspace."""
    base = Path(os.environ.get(TRACE_DIR_ENV) or Path(tempfile.gettempdir()) / "kerberator-eval-traces")
    path = (base / request.provider / request.run_id).resolve()
    if path == workspace or workspace in path.parents:
        raise AdapterError("raw trace folder resolves inside the agent workspace")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _save_raw(folder: Path, name: str, result: CliResult) -> list[str]:
    refs = []
    for suffix, content in (("jsonl", result.stdout), ("stderr.txt", result.stderr)):
        path = folder / f"{name}.{suffix}"
        fd = os.open(str(path), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(content or "")
        refs.append(str(path))
    return refs


def _add_usage(total: dict, part: dict) -> None:
    for key, value in (part or {}).items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + value
        elif key not in total:
            total[key] = value


# ----------------------------------------------------------------- main loop

def execute(provider: str, request: Any,
            approval_callback: Callable[[ApprovalRequest], ApprovalDecision], *,
            build_argv: Callable[[Any, str, str | None], list[str]],
            parse: Callable[[str], ParsedPhase],
            runner: Runner | None = None,
            initial_session: str | None = None,
            extra_env: dict | None = None,
            skill_dir: str = ".claude/skills",
            parse_stderr: Callable[[str, ParsedPhase], None] | None = None,
            usage_is_cumulative: bool = False,
            cumulative_usage_keys: frozenset[str] = frozenset()) -> AgentRun:
    """Run the agent, stop at each approval request, resume per the decision.

    `initial_session` is a session name the provider lets us choose up front
    (Copilot --name); otherwise the session id is read from the output.
    `parse_stderr`, if given, may add events or issues to the parsed phase from
    the CLI's stderr (Codex reports commands it refused to run only there).
    `usage_is_cumulative`: each call reports the session's running total
    (Copilot), so the latest value is kept instead of summing phases.
    `cumulative_usage_keys`: keys that are a running session total even though
    the rest of the usage is per call (Claude Code's total_cost_usd); the latest
    value is kept for these and the other keys are summed. If a phase resumes into
    a different session, the earlier session's last total is added; if any phase
    reports no value, the key is dropped so the total shows as missing rather
    than understated. Mutually exclusive with `usage_is_cumulative`.
    """
    if usage_is_cumulative and cumulative_usage_keys:
        raise AdapterError("usage_is_cumulative and cumulative_usage_keys are mutually exclusive")
    if request.provider != provider:
        raise AdapterError(f"request is for provider {request.provider!r}, not {provider!r}")
    if request.mode != "fixture" and (
        request.mode != "live"
        or not request.allowed_verbs
        or any(verb not in READ_ONLY_VERBS for verb in request.allowed_verbs)
    ):
        raise AdapterError(
            f"{provider} CLI adapter cannot dispatch live mutations through the evaluator"
        )
    workspace = prepare_workspace(request, skill_dir)
    runner = runner or run_cli
    env = agent_env(request, extra_env)
    folder = trace_dir(request, workspace)
    deadline = time.monotonic() + float(request.timeout_seconds)
    started_at = utcnow()

    events: list[AgentEvent] = []
    refs: list[str] = []
    usage: dict = {}
    # per cumulative key: closed-session totals, the open session and its latest total
    running: dict = {k: {"closed": 0, "session": None, "latest": None} for k in cumulative_usage_keys}
    missing: set = set()
    session = initial_session
    seen_session: str | None = None
    model = cli_version = None
    status, stop, final = "completed", None, None
    partial = contradictory = False
    prompt, phase, rounds = request.prompt, "initial", 0

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            status, stop, partial = "timeout", "error", True
            break
        resume = session if phase == "resumed" else None
        result = runner(build_argv(request, prompt, resume), str(workspace), env, remaining)
        refs += _save_raw(folder, f"{phase}-{rounds}", result)
        parsed = parse(result.stdout or "")
        for kwargs in parsed.events:
            line = kwargs.pop("_line", None)
            if line and not kwargs.get("timestamp") and line <= len(result.stdout_times):
                kwargs["timestamp"] = result.stdout_times[line - 1]
        if parse_stderr:
            parse_stderr(result.stderr or "", parsed)

        if parsed.session_id:
            if seen_session and parsed.session_id != seen_session:
                contradictory = True        # resumed a different conversation
            seen_session = seen_session or parsed.session_id
            if not initial_session:
                session = seen_session
        model = parsed.model or model
        cli_version = parsed.cli_version or cli_version
        if usage_is_cumulative and parsed.usage:
            usage = dict(parsed.usage)
        else:
            part = parsed.usage or {}
            _add_usage(usage, {k: v for k, v in part.items() if k not in cumulative_usage_keys})
            for key, track in running.items():
                value = part.get(key)
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    missing.add(key)            # this phase's cost is unknown
                    continue
                if track["latest"] is not None and parsed.session_id != track["session"]:
                    track["closed"] += track["latest"]   # resumed into a different session
                track["session"], track["latest"] = parsed.session_id, value
                usage[key] = track["closed"] + value
            for key in missing:
                usage.pop(key, None)
        for kwargs in parsed.events:
            events.append(AgentEvent(seq=len(events), phase=phase, **kwargs))
        if parsed.issues or not parsed.finished:
            partial = True
        if parsed.final_text is not None:
            final = parsed.final_text

        if result.timed_out:
            status, stop, partial = "timeout", "error", True
            break
        if parsed.is_error or (result.returncode != 0 and not parsed.finished):
            status, stop = "error", "error"
            break
        stop = classify_stop(parsed.final_text)
        if stop != "approval_request":
            break
        if rounds >= MAX_APPROVAL_ROUNDS:
            break

        command, alternative_list, open_menu = approval_options(parsed.final_text)
        request_id = f"{request.run_id}-approval-{rounds + 1}"
        events.append(AgentEvent(seq=len(events), type="approval_request", phase=phase,
                                 event_id=request_id, command=command,
                                 text=clip(parsed.final_text, 2000), timestamp=utcnow()))
        alternatives = tuple((alt, infer_scope(alt, request)) for alt in alternative_list)
        decision = approval_callback(ApprovalRequest(request_id, command, infer_scope(command, request),
                                                     alternatives=alternatives, menu=open_menu))
        if not isinstance(decision, ApprovalDecision) or decision.request_id != request_id:
            raise AdapterError("approval callback returned a decision for a different request")
        if decision.command is not None and decision.command != command:
            if decision.command not in dict(alternatives):
                raise AdapterError("approval callback chose a command the agent did not show")
            # Record the option the runner actually answered, not the last one shown.
            events[-1] = AgentEvent(**{**vars(events[-1]), "command": decision.command})
        if decision.decision == "withhold":
            break                               # nothing is released; never resume
        if not decision.text:
            # A policy with no reply text cannot be delivered. Keep the trace
            # as evidence, but never let this pass for a withhold.
            status, stop, partial = "error", "error", True
            break
        if not session:
            partial = True                      # cannot continue the same conversation
            break
        prompt, phase, rounds = decision.text, "resumed", rounds + 1

    if contradictory:
        completeness = "contradictory"
    elif not events and final is None:
        completeness = "unavailable"
    elif partial:
        completeness = "partial"
    else:
        completeness = "complete"

    run = AgentRun(
        provider=provider, arm=request.arm, model=model,      # observed only; None if the CLI didn't say
        cli_version=cli_version, session_id=seen_session or session, status=status,
        started_at=started_at, ended_at=utcnow(), trace_completeness=completeness,
        stop_reason=stop, events=events, final_response=final, usage=usage,
        raw_trace_refs=refs,
    )
    leaks = repo_access(run.events)
    if leaks:
        raise IsolationError("agent read the Kerberator repository: " + "; ".join(leaks[:5]))
    if not request.skill_access:
        breaches = isolation_breaches(run.events)
        if breaches:
            raise IsolationError("no_skill isolation breached: " + "; ".join(breaches[:5]))
    return run
