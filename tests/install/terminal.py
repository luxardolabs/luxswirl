"""Runs a command on a terminal of its own, and ends it as a user does.

terminal.py drop|interrupt TEXT LOG COMMAND...

Once the command has printed TEXT, `drop` takes the terminal away, as a lost ssh connection does, and
hangs up on the command and all that it runs, as the login shell then does. `interrupt` presses Ctrl-C,
and twice more while the command is ending. What it printed goes to LOG, and its exit code is this one's.
TEXT can be @FILE: once that file is there.

Ctrl-C and the end of the terminal end the command as they do a user's, whatever this was started with: a
shell without job control starts what it puts in the background deaf to Ctrl-C, as `make check` does its legs.
"""

import contextlib
import os
import pty
import signal
import sys
import time

how, text, log, *command = sys.argv[1:]
child, terminal = pty.fork()
if child == 0:
    for heard in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
        signal.signal(heard, signal.SIG_DFL)
    os.execvp(command[0], command)
os.set_blocking(terminal, False)
printed, presses, press_at = b"", 0, 0.0
while True:
    try:
        printed += os.read(terminal, 65536)
    except BlockingIOError:
        time.sleep(0.05)
    except OSError:
        # The command has ended, and its side of the terminal is closed.
        break
    if not (
        os.path.exists(text[1:]) if text.startswith("@") else text.encode() in printed
    ):
        continue
    if how == "drop":
        break
    if presses < 3 and time.monotonic() >= press_at:
        os.write(terminal, b"\x03")
        presses, press_at = presses + 1, time.monotonic() + 2
os.close(terminal)
if how == "drop":
    with contextlib.suppress(ProcessLookupError):
        os.killpg(child, signal.SIGHUP)
with open(log, "wb") as kept:
    kept.write(printed)
sys.exit(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) % 256)
