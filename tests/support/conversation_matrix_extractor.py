"""macOS does not allow sandbox_init twice in the same process tree.

The fixture's network sandbox and the worker's stricter profile are siblings.
One inherited descriptor accepts bounded synthetic bytes. No files, commands,
network destinations or executable paths can be requested by the fixture.
"""

import base64
import json
import os
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager

from agentbridge.core import conversation_media as media


def launch():
    with _pair() as (parent, child):
        with subprocess.Popen(
            [
                "/usr/bin/sandbox-exec",
                "-p",
                '(version 1) (allow default) (deny network-outbound) (allow network-outbound (remote ip "localhost:*"))',
                sys.executable,
                "-B",
                "-u",
                "-m",
                "tests.support.conversation_matrix",
                *sys.argv[1:],
            ],
            pass_fds=(child.fileno(),),
            env={**os.environ, "AB_FIXTURE_PAGE_PIPE": str(child.fileno())},
        ) as proc:
            child.close()
            with parent.makefile("rwb") as pipe:
                while line := pipe.readline(9 * 1024 * 1024):
                    try:
                        record = json.loads(line)
                        if (
                            record["op"] not in ("text", "inspect", "render")
                            or record["mime"] not in media.FORMATS
                            or type(record["page"]) is not int
                            or not 1 <= record["page"] <= media.MAX_PAGES
                        ):
                            raise ValueError
                        output = media._run(
                            base64.b64decode(record["body"], validate=True),
                            record["mime"],
                            record["page"],
                            record["op"],
                        )
                    except media.Refused as error:
                        output = {"denied": str(error)}
                    except Exception:
                        output = {"denied": "隔离作业不可用"}
                    pipe.write(json.dumps(output).encode() + b"\n")
                    pipe.flush()
            return proc.wait()


@contextmanager
def _pair():
    parent, child = socket.socketpair()
    with parent, child:
        yield parent, child


def connect():
    conduit = socket.socket(fileno=int(os.environ.pop("AB_FIXTURE_PAGE_PIPE")))
    conduit.set_inheritable(False)
    pipe = conduit.makefile("rwb")
    lock = threading.Lock()

    def call(body, mime, page, op):
        with lock:
            pipe.write(
                json.dumps(
                    {"body": base64.b64encode(body).decode(), "op": op, "mime": mime, "page": page}
                ).encode()
                + b"\n"
            )
            pipe.flush()
            reply = json.loads(pipe.readline(2 * 1024 * 1024))
        if "denied" in reply:
            raise media.Refused(reply["denied"])
        return reply

    media._run = call


if __name__ == "__main__":
    sys.exit(launch())
