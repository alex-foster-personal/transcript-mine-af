# Notes for coding agents

- The tool is one file, `tmine.py`. Tests are in `tests/`.
- Test: `python3 -m unittest discover -s tests -v`
- Python 3.11 or newer, standard library only.
- It must stay read-only on transcripts and must not use the network.
- Any transcript text written to output goes through `redact()`.
- Do not copy real transcripts, or anything from them, into this repository. Invent test data.
