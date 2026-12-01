"""Lines on stdout about what is being done"""

from __future__ import annotations

import sys
from datetime import datetime


def print_stamped(message: str) -> None:
    """Print message with a timestamp; a name the output encoding cannot hold
    is escaped instead of stopping the run (ENTRY-06)"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
    line = f"{timestamp} - {message}"
    try:
        print(line)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding
        print(line.encode(encoding, "backslashreplace").decode(encoding))
