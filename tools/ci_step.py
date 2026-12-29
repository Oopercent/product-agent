"""Expose failures before the test runner starts in public Actions annotations."""
from collections import deque
from pathlib import Path
import subprocess
import sys

from run_tests import annotate

tail = deque(maxlen=12)
with subprocess.Popen([sys.executable, "-B", "-u", *sys.argv[1:]], stdout=subprocess.PIPE,
                      stderr=subprocess.STDOUT, encoding="utf-8", errors="replace") as child:
    for line in child.stdout:
        print(line, end="", flush=True)
        tail.append(line)
if child.returncode:
    annotate(Path(sys.argv[1]).name, "".join(tail))
sys.exit(child.returncode)
