#!/usr/bin/env python3
"""Stands in for mcp-server/press-prompt.py in e2e.py: passes each step to the test over loopback. It never touches
the desktop; with no test listening, every step fails."""
import os
import socket
import sys

with socket.create_connection(("127.0.0.1", int(os.environ["E2E_PRESS_PORT"])), timeout=10) as s:
    f = s.makefile("rw")
    for line in sys.stdin:
        f.write(line)
        f.flush()
        print(f.readline(), end="", flush=True)
