#!/usr/bin/env python3
"""Run unattended Codex or Claude Code sessions on your self-hosted server."""
from run_codex import main

if __name__ == "__main__":
    raise SystemExit(main(local=True))
