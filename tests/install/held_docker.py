"""Docker's socket with one step held back, to cut a script off exactly there.

held_docker.py start|create WORDS SOCKET MARK

It hands all it is asked on to Docker. The first time that a container whose command holds WORDS is to be
started (`start`), that never reaches Docker, so the container stays as it was made. With `create`, the
request that makes it reaches Docker only 5 seconds after whoever asked has gone, as from a busy machine.
MARK is written as the step is held back, and MARK.made, with Docker's answer, once it has made one.
"""

import json
import re
import socket
import sys
import threading
import time
from pathlib import Path

how, words, path, mark = sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])
first = threading.Lock()


def docker() -> socket.socket:
    """Return a connection to Docker itself."""
    there = socket.socket(socket.AF_UNIX)
    there.connect("/var/run/docker.sock")
    return there


def command_of(container: str) -> str:
    """Return the command that a container was made with."""
    with docker() as there:
        there.sendall(
            f"GET /containers/{container}/json HTTP/1.0\r\nHost: docker\r\n\r\n".encode()
        )
        answer = b"".join(iter(lambda: there.recv(65536), b""))
    return " ".join(json.loads(answer.split(b"\r\n\r\n", 1)[1])["Config"]["Cmd"] or [])


def is_the_one(request: bytes) -> bool:
    """Tell whether this request is the step to hold back."""
    line, _, rest = request.partition(b"\r\n")
    if how == "create":
        body = rest.partition(b"\r\n\r\n")[2]
        return b"/containers/create" in line and words in " ".join(
            json.loads(body).get("Cmd") or []
        )
    started = re.match(rb"POST \S*/containers/(\w+)/start", line)
    return bool(started) and words in command_of(started[1].decode())


def whole(request: bytes) -> bool:
    """Tell whether all of a request to make a container is here."""
    head, end, body = request.partition(b"\r\n\r\n")
    length = re.search(rb"(?i)\r\ncontent-length: *(\d+)", head)
    return bool(end) and len(body) >= int(length[1] if length else 0)


def hand_on(source: socket.socket, target: socket.socket) -> None:
    """Hand on what one side says until it has said all."""
    try:
        while data := source.recv(65536):
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
    except OSError:
        target.close()


def serve(client: socket.socket) -> None:
    """Hand one connection on, less the step that is held back."""
    there = docker()
    threading.Thread(target=hand_on, args=(there, client), daemon=True).start()
    try:
        while data := client.recv(65536):
            while re.match(rb"POST \S*/containers/create", data) and not whole(data):
                data += client.recv(65536)
            if (
                data.startswith(b"POST ")
                and is_the_one(data)
                and first.acquire(blocking=False)
            ):
                mark.touch()
                while client.recv(65536):
                    pass
                if how == "create":
                    time.sleep(5)
                    with docker() as late:
                        late.sendall(data)
                        mark.with_suffix(".made").write_bytes(late.recv(65536))
                return
            there.sendall(data)
        there.shutdown(socket.SHUT_WR)
    except OSError:
        there.close()


with socket.socket(socket.AF_UNIX) as listening:
    listening.bind(path)
    listening.listen(64)
    while True:
        threading.Thread(
            target=serve, args=(listening.accept()[0],), daemon=True
        ).start()
