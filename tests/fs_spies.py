"""Spies shared by tests (imported as a plain module: tests/ is on sys.path)."""

import os
import subprocess


class FindSpy:
    """Record every external `find` invocation (findmnt/blkid are ignored)."""

    def __init__(self, monkeypatch):
        self.calls = []
        real_run = subprocess.run

        def spy(cmd, *args, **kwargs):
            if cmd and os.path.basename(str(cmd[0])) == "find":
                self.calls.append(list(map(str, cmd)))
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", spy)
