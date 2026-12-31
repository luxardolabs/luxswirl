"""Runs a command, and ends it and all it started by a signal once it has come to a step.

signalled.py SIGNAL FILE COMMAND...

Once FILE is there, the command's process group gets SIGNAL (HUP, INT or TERM), as from a terminal, or
from a machine that stops. This ends as the command does, with 1 where the signal itself ended it.

The command hears each of them, whatever this was started with: a shell without job control starts what
it puts in the background deaf to Ctrl-C.
"""

import os
import signal
import sys
import time
from pathlib import Path

name, step, *command = sys.argv[1:]
child = os.fork()
if child == 0:
    os.setsid()
    for heard in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(heard, signal.SIG_DFL)
    os.execvp(command[0], command)
until = time.monotonic() + 60
while not Path(step).exists() and time.monotonic() < until:
    time.sleep(0.05)
os.killpg(child, getattr(signal, f"SIG{name}"))
status = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
sys.exit(status if status >= 0 else 1)
