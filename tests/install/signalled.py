"""Runs a command, and ends it and all it started by a signal once it has come to a step.

signalled.py SIGNAL FILE COMMAND...

Once FILE is there, the command's process group gets SIGNAL (HUP, INT or TERM), as from a terminal, or
from a machine that stops. With ALONE after the signal's name (TERM-ALONE) the command itself gets it, and
nothing that it runs. This ends as a shell says the command did: 128 and the signal's number for one that
ended by it.

The command hears each of them, whatever this was started with: a shell without job control starts what
it puts in the background deaf to Ctrl-C.
"""

import os
import signal
import sys
import time
from pathlib import Path

name, step, *command = sys.argv[1:]
name, _, alone = name.partition("-")
child = os.fork()
if child == 0:
    os.setsid()
    for heard in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(heard, signal.SIG_DFL)
    os.execvp(command[0], command)
until = time.monotonic() + 60
while not Path(step).exists() and time.monotonic() < until:
    time.sleep(0.05)
# What made FILE has ended by then: a shell takes no notice of a Ctrl-C while a command of its ends well.
time.sleep(0.5)
(os.kill if alone else os.killpg)(child, getattr(signal, f"SIG{name}"))
ends_by = time.monotonic() + 20
status = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
if time.monotonic() > ends_by:
    sys.exit("the command went on after the signal")
sys.exit(status if status >= 0 else 128 - status)
