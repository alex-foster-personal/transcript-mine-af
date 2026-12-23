# transcript-mine-af

`tmine` is a read-only command line miner for Claude Code and Codex CLI transcripts that lists the prompts a person typed and counts signs of wasted agent effort, such as repeated failing commands. It is for people who run coding agents and want to see, from their own logs, where sessions go wrong.

Started Thu 8 Oct 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

![Counts of retried failures, repeated reads and waiting found in a coding agent's log, then the prompts a person typed with a password hidden.](docs/demo.svg)

## Requirements

- Python 3.11 or newer. No other packages.

## Install

Nothing to install. Clone or download this repository and run `tmine.py` from it.

## Use

```bash
python3 tmine.py prompts ~/.claude/projects > prompts.jsonl
python3 tmine.py detect ~/.claude/projects ~/.codex/sessions > signals.jsonl
```

A path is a transcript file or a directory searched for `*.jsonl`. The format is detected per file. Exit code 0 means at least one file was read, 3 means none was, 2 means bad arguments or config.

A `prompts` line (made-up values):

```json
{"harness": "claude", "session_id": "example-session", "cwd": "/srv/example-project", "ts": "2030-01-01T09:00:00Z", "text": "add a greeting for Example Person"}
```

### Config file

```bash
cp tmine.example.toml tmine.toml
python3 tmine.py detect --config tmine.toml
```

The file can set the default `paths`, extra `redact` patterns, `max_chars` and the thresholds. See [tmine.example.toml](tmine.example.toml). It is read only when you pass `--config`. Paths on the command line replace the configured ones, and `--max-chars` replaces `max_chars`.

## Signals

`detect` writes one JSON line per transcript file, with `harness`, `session_id`, `cwd`, `model`, `start`, `end`, `prompts`, `tool_calls`, `tool_errors` and:

| Field | Meaning, with default thresholds |
|:--|:--|
| `denials`, `denied_tools` | Tool results saying a person or a policy refused the call |
| `limit_hits` | Failed calls naming a usage or rate limit, a 401 or an expired login |
| `missing_tools` | Command-not-found style results |
| `retried_failures` | Distinct commands that failed 3 or more times |
| `rereads`, `most_read` | Files read more than 3 times |
| `big_reads` | Reads returning 1,000 lines or more |
| `poll_loops` | Commands with `sleep N`, `watch -n` or an until-sleep loop |
| `compactions` | Context compactions |
| `parked_questions` | A reply ending in `?` answered by a person more than 30 minutes later |
| `largest_result_chars` | Length of the biggest tool result |
| `skills` | Skills invoked |

Each count points at something to look at. It is not a verdict.

## How it works

Each file is read line by line into a list of prompts and tool calls, and the signals are counted from those with fixed rules and regular expressions. No model is called and nothing is sent over the network. Transcripts are opened for reading only, and results go to standard output.

Before text from a transcript is written out, common secret shapes are masked (GitHub, `sk-` style, Slack, AWS access key ids, Tailscale and Doppler tokens, bearer headers, JWTs, `*TOKEN=`, `*SECRET=`, `*PASSWORD=`, `*API_KEY=` and `*AUTHKEY=` assignments), your `redact` patterns are applied, and each field is cut to `max_chars`.

## Test

```bash
python3 -m unittest discover -s tests -v
```

The tests build made-up transcripts in a temporary directory.

## Known gaps

- Masking is pattern based. Passwords in other forms, private keys, names, host names and file paths can get through. Read the output before you share it.
- Both transcript formats belong to their vendors and can change. The tests use made-up files that imitate them, so they do not show that a current release is read correctly.
- Codex: `rereads`, `most_read` and `big_reads` stay at zero, compressed `.jsonl.zst` files are not read, and a failure is noticed only when the output states an exit code as `exit_code` or `Exit code`.
- Text matching can be wrong both ways. A successful result that merely quotes a refusal message counts as a denial.
- Replayed history is dropped for Claude Code only, and within one file only. History copied into another file is counted again.
- Claude Code subagent turns are skipped, so a file holding only those shows zero counts.
- Injected text is recognised by a short list of prefixes, so some of it may be listed as a prompt.
- Other agents and cloud sessions are not read.

## Licence

Apache-2.0, see [LICENSE](LICENSE). Copyright 2026 Alex Foster.
