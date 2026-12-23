#!/usr/bin/env python3
"""tmine: read-only miner for coding-agent transcripts.

Two commands, standard library only, both read-only on the transcripts they are given:

  tmine.py prompts [<path>...]   one JSON line per human prompt (tool results, replayed
                                 uuids, subagent turns and injected meta turns left out)
  tmine.py detect  [<path>...]   one JSON line per transcript file with waste signals

<path> is a transcript file or a directory searched for *.jsonl. Paths can also come from a
config file (--config). The format is detected per file: Claude Code or Codex.
Text copied from a transcript into the output is masked for common secret shapes and cut to
max_chars. Masking is pattern based and cannot catch everything.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator

SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"tskey-[A-Za-z0-9-]{10,}"),
    re.compile(r"dp\.(?:st|pt|sa|ct)\.(?:[A-Za-z0-9_-]+\.)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}=*"),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY|AUTHKEY)[A-Z0-9_]*)=(?:\"[^\"]*\"|'[^']*'|\S+)"),
]

# Tool-result text that means a person or a policy refused the call.
DENIAL_RE = re.compile(
    r"doesn't want to proceed|permission to use .* (?:has been|was) denied|was blocked by|"
    r"denied by (?:auto|the auto)[- ]?mode|requires approval|user rejected|tool use was rejected",
    re.I,
)
LIMIT_RE = re.compile(
    r"usage limit|rate limit|429 too many|hit your (?:session|weekly) limit|401 unauthorized|"
    r"please (?:run /login|log in)|oauth token (?:has )?expired|credit balance is too low",
    re.I,
)
NOT_FOUND_RE = re.compile(r"command not found|executable file not found|failed to run command|is not recognized as", re.I)
POLL_RE = re.compile(r"\bsleep\s+\d+|\bwatch\s+-n|until .*; do .*sleep", re.I)

# Settings a config file may change, with their defaults.
DEFAULTS = {
    "max_chars": 400,
    "big_read_lines": 1000,  # a Read returning at least this many lines is "big"
    "reread_limit": 3,  # a file read more than this many times is a reread
    "retry_limit": 3,  # a command failing at least this many times is a retried failure
    "park_idle_minutes": 30,  # a question left unanswered longer than this is "parked"
}


class ConfigError(Exception):
    pass


def load_config(path: str | None) -> dict:
    """Defaults, overlaid with the TOML file at `path` when one is named."""
    cfg = {**DEFAULTS, "paths": [], "redact": []}
    if path is None:
        return cfg
    file = Path(path).expanduser()
    try:
        with file.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    for key, value in data.items():
        if key in DEFAULTS:
            if type(value) is not int or value < 1:
                raise ConfigError(f"config {key} must be a whole number of 1 or more")
        elif key in ("paths", "redact"):
            if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
                raise ConfigError(f"config {key} must be a list of non-empty strings")
        else:
            raise ConfigError(f"unknown config key: {key}")
        cfg[key] = value
    # Relative paths are relative to the config file, not the current directory.
    cfg["paths"] = [str(file.parent / Path(v).expanduser()) for v in cfg["paths"]]
    try:
        cfg["redact"] = [re.compile(v) for v in cfg["redact"]]
    except re.error as exc:
        raise ConfigError(f"bad regular expression in config redact: {exc}") from exc
    return cfg


def redact(text: str, max_chars: int = DEFAULTS["max_chars"], extra: Iterable[re.Pattern] = ()) -> str:
    for pat in extra:  # first, so a built-in mask cannot break up a user's match
        text = pat.sub("[REDACTED]", text)
    for pat in SECRET_PATTERNS:
        text = pat.sub(lambda m: (m.group(1) + "=[REDACTED]") if m.lastindex else "[REDACTED]", text)
    text = " ".join(text.split())
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass
class ToolCall:
    name: str
    command: str = ""
    path: str = ""
    error: bool = False
    result: str = ""  # first 4,000 chars only
    result_len: int = 0
    result_lines: int = 0


@dataclass
class Session:
    harness: str
    session_id: str = ""
    cwd: str = ""
    model: str = ""
    start: str = ""
    end: str = ""
    prompts: list[dict] = field(default_factory=list)
    calls: list[ToolCall] = field(default_factory=list)
    compactions: int = 0
    skills: list[str] = field(default_factory=list)
    # (timestamp, kind, text) for human prompts ("user") and assistant prose ("assistant")
    turns: list[tuple[str, str, str]] = field(default_factory=list)


def _lines(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue  # a torn last line of a live session
            if isinstance(rec, dict):
                yield rec


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(str(b.get("text", "")))
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(parts)
    return ""


def detect_harness(path: Path) -> str:
    if path.name.startswith("rollout-"):
        return "codex"
    for rec in _lines(path):
        if rec.get("type") in ("session_meta", "response_item", "event_msg", "turn_context"):
            return "codex"
        if "sessionId" in rec or rec.get("type") in ("user", "assistant", "summary"):
            return "claude"
    return "unknown"


def _is_injected(text: str) -> bool:
    t = text.lstrip()
    return t.startswith(("<local-command", "<command-name>", "Caveat:", "<system-reminder>", "[Request interrupted"))


def read_claude(path: Path) -> Session:
    s = Session(harness="claude")
    seen: set[str] = set()
    pending: dict[str, ToolCall] = {}
    boundaries = summaries = 0  # one compaction can leave both kinds of record
    for rec in _lines(path):
        ts = str(rec.get("timestamp") or "")
        if ts:
            s.start = s.start or ts
            s.end = ts
        s.session_id = s.session_id or str(rec.get("sessionId") or "")
        s.cwd = s.cwd or str(rec.get("cwd") or "")
        uid = rec.get("uuid")
        if uid:
            if uid in seen:
                continue  # resumed sessions replay history with the same uuids
            seen.add(uid)
        rtype = rec.get("type")
        if rtype == "system" and rec.get("subtype") == "compact_boundary":
            boundaries += 1
            continue
        if rec.get("isCompactSummary"):
            summaries += 1
            continue
        if rec.get("isSidechain"):
            continue  # subagent turns are not the human's or the main loop's
        msg = _dict(rec.get("message"))
        content = msg.get("content")
        if rtype == "assistant":
            s.model = s.model or str(msg.get("model") or "")
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    inp = _dict(b.get("input"))
                    call = ToolCall(
                        name=str(b.get("name") or ""),
                        command=str(inp.get("command", "")),
                        path=str(inp.get("file_path") or inp.get("path") or ""),
                    )
                    if call.name == "Skill":
                        s.skills.append(str(inp.get("skill", "")))
                    s.calls.append(call)
                    pending[b.get("id", "")] = call
                elif b.get("type") == "text" and b.get("text"):
                    s.turns.append((ts, "assistant", str(b["text"])))
        elif rtype == "user":
            blocks = content if isinstance(content, list) else []
            results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
            for b in results:
                call = pending.pop(b.get("tool_use_id", ""), None)
                if call is not None:
                    call.error = bool(b.get("is_error"))
                    full = _text_of(b.get("content"))
                    call.result, call.result_len, call.result_lines = full[:4000], len(full), len(full.splitlines())
            if results or rec.get("isMeta"):
                continue  # tool results arrive as user turns; meta turns are injected
            text = _text_of(content)
            if text and not _is_injected(text):
                s.prompts.append({"ts": ts, "text": text})
                s.turns.append((ts, "user", text))
    s.compactions = max(boundaries, summaries)
    return s


def read_codex(path: Path) -> Session:
    s = Session(harness="codex")
    pending: dict[str, ToolCall] = {}
    for rec in _lines(path):
        ts = str(rec.get("timestamp") or "")
        if ts:
            s.start = s.start or ts
            s.end = ts
        rtype = rec.get("type")
        p = _dict(rec.get("payload"))
        ptype = str(p.get("type") or "")
        if rtype == "session_meta":
            s.session_id = str(p.get("id") or p.get("session_id") or "")
            s.cwd = str(p.get("cwd") or "")
        elif rtype == "turn_context":
            s.model = s.model or str(p.get("model") or "")
        elif rtype == "compacted":
            s.compactions += 1
        elif rtype == "event_msg" and ptype == "user_message":
            text = str(p.get("message", ""))
            if text and not _is_injected(text):
                s.prompts.append({"ts": ts, "text": text})
                s.turns.append((ts, "user", text))
        elif rtype == "event_msg" and ptype == "agent_message":
            s.turns.append((ts, "assistant", str(p.get("message", ""))))
        elif rtype == "response_item" and ptype.endswith("_call"):
            args = p.get("arguments") or p.get("input") or p.get("action") or ""
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {"command": args}
            cmd = args.get("command", "") if isinstance(args, dict) else ""
            if isinstance(cmd, list):
                cmd = " ".join(str(c) for c in cmd)
            call = ToolCall(name=str(p.get("name") or ptype), command=str(cmd))
            s.calls.append(call)
            pending[p.get("call_id", "")] = call
        elif rtype == "response_item" and ptype.endswith("_call_output"):
            call = pending.pop(p.get("call_id", ""), None)
            out = p.get("output", "")
            if call is not None:
                text = out if isinstance(out, str) else json.dumps(out)
                call.result, call.result_len, call.result_lines = text[:4000], len(text), len(text.splitlines())
                m = re.search(r'"?exit_code"?\s*[:=]\s*(-?\d+)|Exit code:? (-?\d+)', text)
                code = next((g for g in (m.groups() if m else ()) if g is not None), None)
                call.error = code is not None and code != "0"
    return s


def read_session(path: Path) -> Session | None:
    h = detect_harness(path)
    if h == "claude":
        return read_claude(path)
    if h == "codex":
        return read_codex(path)
    return None


def iter_files(paths: Iterable[str]) -> Iterator[Path]:
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            yield from sorted(p.rglob("*.jsonl"))
        elif p.is_file():
            yield p
        else:
            print(f"tmine: not found: {raw}", file=sys.stderr)


def detect(s: Session, cfg: dict | None = None) -> dict:
    """Deterministic waste signals for one session. Every number is a count, not a judgment."""
    cfg = cfg or load_config(None)

    def clean(text: str) -> str:
        return redact(text, cfg["max_chars"], cfg["redact"])

    reads = Counter(c.path for c in s.calls if c.name == "Read" and c.path)
    big_reads = sum(1 for c in s.calls if c.name == "Read" and c.result_lines >= cfg["big_read_lines"])
    failed = Counter(c.command.strip() for c in s.calls if c.error and c.command.strip())
    denials = [c for c in s.calls if DENIAL_RE.search(c.result)]
    limits = [c for c in s.calls if c.error and LIMIT_RE.search(c.result)]
    missing = [c for c in s.calls if (c.error or c.result_len < 300) and NOT_FOUND_RE.search(c.result)]
    polls = [c for c in s.calls if POLL_RE.search(c.command)]
    largest = max((c.result_len for c in s.calls), default=0)

    # Parked on a question: assistant prose ending in "?", then the next human prompt
    # arrives more than park_idle_minutes later.
    parked = 0
    for (ts, kind, text), nxt in zip(s.turns, s.turns[1:] + [("", "", "")]):
        if kind != "assistant" or not text.rstrip().endswith("?"):
            continue
        a, b = parse_ts(ts), parse_ts(nxt[0]) if nxt[1] == "user" else None
        if a and b and (b - a).total_seconds() > cfg["park_idle_minutes"] * 60:
            parked += 1

    return {
        "harness": s.harness,
        "session_id": clean(s.session_id),
        "cwd": clean(s.cwd),
        "model": clean(s.model),
        "start": clean(s.start),
        "end": clean(s.end),
        "prompts": len(s.prompts),
        "tool_calls": len(s.calls),
        "tool_errors": sum(1 for c in s.calls if c.error),
        "denials": len(denials),
        "denied_tools": sorted({clean(c.name) for c in denials}),
        "limit_hits": len(limits),
        "missing_tools": len(missing),
        "retried_failures": sum(1 for n in failed.values() if n >= cfg["retry_limit"]),
        "rereads": sum(1 for n in reads.values() if n > cfg["reread_limit"]),
        "most_read": [clean(p) for p, n in reads.most_common(3) if n > cfg["reread_limit"]],
        "big_reads": big_reads,
        "poll_loops": len(polls),
        "compactions": s.compactions,
        "skills": sorted({clean(k) for k in s.skills}),
        "largest_result_chars": largest,
        "parked_questions": parked,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tmine", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("prompts", "detect"):
        sp = sub.add_parser(name)
        sp.add_argument("paths", nargs="*", help="transcript files or directories")
        sp.add_argument("--config", help="TOML settings file, see tmine.example.toml")
        sp.add_argument("--max-chars", type=int, help="cut every text field to this length")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        ap.error(str(exc))
    if args.max_chars is not None:
        if args.max_chars < 1:
            ap.error("--max-chars must be 1 or more")
        cfg["max_chars"] = args.max_chars
    paths = args.paths or cfg["paths"]
    if not paths:
        ap.error("no transcripts named: pass a path, or set paths in a --config file")

    def clean(text: str) -> str:
        return redact(text, cfg["max_chars"], cfg["redact"])

    n = 0
    for f in iter_files(paths):
        try:
            s = read_session(f)
        except OSError as exc:
            print(f"tmine: cannot read {f}: {exc.strerror}", file=sys.stderr)
            continue
        if s is None:
            continue
        n += 1
        if args.cmd == "prompts":
            for p in s.prompts:
                print(json.dumps({"harness": s.harness, "session_id": clean(s.session_id), "cwd": clean(s.cwd),
                                  "ts": clean(p["ts"]), "text": clean(p["text"])}))
        else:
            print(json.dumps(detect(s, cfg)))
    if n == 0:
        print("tmine: no transcripts read", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
