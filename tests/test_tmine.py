"""Tests for tmine. Every transcript here is invented and built on the fly."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import tmine  # noqa: E402

SID = "example-session"
CWD = "/srv/example-project"


def filler(prefix, length=32):
    """An obviously invented secret: the prefix a mask looks for, then nothing but X."""
    return prefix.ljust(len(prefix) + length, "X")


FAKE_TOKEN = filler("ghp_")


def write(path, records):
    # The unfinished last line imitates a session that is still being written.
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + '{"unfinished": ')
    return path


def user(uid, ts, content, **extra):
    return {"type": "user", "uuid": uid, "sessionId": SID, "cwd": CWD, "timestamp": ts,
            "message": {"role": "user", "content": content}, **extra}


def assistant(uid, ts, blocks):
    return {"type": "assistant", "uuid": uid, "sessionId": SID, "cwd": CWD, "timestamp": ts,
            "message": {"role": "assistant", "model": "example-model", "content": blocks}}


def call(n, name, inp, output, error=False):
    ts = "2030-01-01T09:05:00Z"
    return [
        assistant(f"call-{n}", ts, [{"type": "tool_use", "id": f"id-{n}", "name": name, "input": inp}]),
        user(f"result-{n}", ts, [{"type": "tool_result", "tool_use_id": f"id-{n}",
                                  "content": output, "is_error": error}]),
    ]


def claude_file(directory):
    first = user("p1", "2030-01-01T09:00:00Z", "add a greeting for Example Person")
    records = [
        first,
        user("meta", "2030-01-01T09:00:01Z", "injected context", isMeta=True),
        user("local", "2030-01-01T09:00:02Z", "<local-command-stdout>done</local-command-stdout>"),
    ]
    for i in range(4):
        records += call(f"read{i}", "Read", {"file_path": f"{CWD}/app.py"}, "\n".join(["line"] * (1000 if i == 0 else 5)))
    for i in range(3):
        records += call(f"fail{i}", "Bash", {"command": "make check"}, "Exit code 2", error=True)
    records += call("deny", "Bash", {"command": "rm -r build"}, "Permission to use Bash has been denied.", True)
    records += call("poll", "Bash", {"command": "sleep 5; curl https://example.com"}, "waiting")
    records += call("missing", "Bash", {"command": "frobnicate"}, "frobnicate: command not found", True)
    records += call("skill", "Skill", {"skill": "example-skill"}, "ok")
    records += call("limit", "Bash", {"command": "curl https://example.com/api"}, "429 Too Many Requests", True)
    records += [
        {"type": "system", "subtype": "compact_boundary", "uuid": "compact", "sessionId": SID},
        user("summary", "2030-01-01T09:09:00Z", "summary of the session so far", isCompactSummary=True),
        assistant("ask", "2030-01-01T09:10:00Z", [{"type": "text", "text": "Should I continue?"}]),
        user("p2", "2030-01-01T10:00:00Z", f"yes, the token is {FAKE_TOKEN}"),
        first,  # replayed after a resume
        user("side", "2030-01-01T10:01:00Z", "subagent instructions", isSidechain=True),
    ]
    return write(directory / f"{SID}.jsonl", records)


def codex_file(directory):
    def rec(kind, payload):
        return {"timestamp": "2030-01-02T09:00:00Z", "type": kind, "payload": payload}

    return write(directory / "rollout-example.jsonl", [
        rec("session_meta", {"id": "example-codex", "cwd": CWD}),
        rec("turn_context", {"model": "example-model"}),
        rec("event_msg", {"type": "user_message", "message": "run the checks"}),
        rec("response_item", {"type": "function_call", "name": "shell", "call_id": "c1",
                              "arguments": json.dumps({"command": ["make", "check"]})}),
        rec("response_item", {"type": "function_call_output", "call_id": "c1",
                              "output": json.dumps({"output": "boom", "metadata": {"exit_code": 2}})}),
        rec("compacted", {"message": "summary"}),
    ])


class TmineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = tmine.main([str(a) for a in args])
            except SystemExit as exc:
                code = exc.code
        return code, [json.loads(line) for line in out.getvalue().splitlines()], err.getvalue()

    def config(self, text):
        path = self.dir / "tmine.toml"
        path.write_text(text)
        return path

    def test_prompts_keep_only_human_turns_and_mask_tokens(self):
        code, rows, _ = self.run_cli("prompts", claude_file(self.dir))
        self.assertEqual(code, 0)
        self.assertEqual([r["text"] for r in rows],
                         ["add a greeting for Example Person", "yes, the token is [REDACTED]"])

    def test_each_signal_is_counted(self):
        d = tmine.detect(tmine.read_claude(claude_file(self.dir)))
        expected = {"prompts": 2, "tool_calls": 12, "tool_errors": 6, "denials": 1, "denied_tools": ["Bash"],
                    "limit_hits": 1, "missing_tools": 1, "retried_failures": 1, "rereads": 1,
                    "most_read": [f"{CWD}/app.py"], "big_reads": 1, "poll_loops": 1, "compactions": 1,
                    "skills": ["example-skill"], "parked_questions": 1, "model": "example-model"}
        self.assertEqual({k: d[k] for k in expected}, expected)

    def test_codex_file(self):
        path = codex_file(self.dir)
        self.assertEqual(tmine.detect_harness(path), "codex")
        session = tmine.read_codex(path)
        self.assertEqual([p["text"] for p in session.prompts], ["run the checks"])
        self.assertEqual(session.calls[0].command, "make check")
        d = tmine.detect(session)
        self.assertEqual((d["session_id"], d["tool_errors"], d["compactions"]), ("example-codex", 1, 1))

    def test_redact_cuts_length(self):
        self.assertEqual(len(tmine.redact("a" * 1000, 50)), 50)

    def test_redact_masks_each_documented_shape(self):
        prefixes = ["sk-", "xoxb-", "tskey-", "dp.st.", "dp.st.dev.", "Bearer "]
        shapes = [FAKE_TOKEN, filler("AKIA", 16), ".".join([filler("eyJ"), filler(""), filler("")])]
        shapes += [filler(p) for p in prefixes]
        for shape in shapes:
            with self.subTest(shape=shape):
                self.assertEqual(tmine.redact(shape), "[REDACTED]")
        for name in ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "AUTHKEY"):
            with self.subTest(name=name):
                for value in ("value", '"two words"', "'two words'"):
                    self.assertEqual(tmine.redact(f"X_{name}={value} rest"), f"X_{name}=[REDACTED] rest")

    def test_config_sets_paths_thresholds_and_extra_masks(self):
        claude_file(self.dir)
        cfg = self.config('paths = ["."]\nredact = ["Example Person"]\nreread_limit = 4\n')
        code, rows, _ = self.run_cli("prompts", "--config", cfg)
        self.assertEqual((code, rows[0]["text"]), (0, "add a greeting for [REDACTED]"))
        _, rows, _ = self.run_cli("detect", "--config", cfg)
        self.assertEqual(rows[0]["rereads"], 0)

    def test_example_config_loads(self):
        cfg = tmine.load_config(str(ROOT / "tmine.example.toml"))
        self.assertEqual({k: cfg[k] for k in tmine.DEFAULTS}, tmine.DEFAULTS)
        self.assertEqual((len(cfg["paths"]), len(cfg["redact"])), (2, 2))

    def test_bad_settings_are_refused(self):
        for text in ("unknown = 1", "max_chars = 0", "max_chars = true", 'paths = "x"', "redact = ['(']", "="):
            with self.subTest(text=text), self.assertRaises(tmine.ConfigError):
                tmine.load_config(str(self.config(text)))
        code, _, err = self.run_cli("detect", "--config", self.dir / "absent.toml")
        self.assertEqual(code, 2)
        self.assertIn("cannot read config", err)

    def test_no_path_is_an_error(self):
        code, _, err = self.run_cli("detect")
        self.assertEqual(code, 2)
        self.assertIn("no transcripts named", err)

    def test_nothing_read_exits_3(self):
        self.assertEqual(self.run_cli("detect", self.dir)[0], 3)

    def test_odd_record_shapes_do_not_crash(self):
        path = write(self.dir / "odd.jsonl", [{"type": "user", "sessionId": 1, "message": "text"},
                                              {"type": "assistant", "cwd": 2, "timestamp": 3}])
        self.assertEqual(self.run_cli("detect", path)[0], 0)


if __name__ == "__main__":
    unittest.main()
