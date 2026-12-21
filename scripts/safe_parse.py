#!/usr/bin/env python3
"""Trial-parse large sources in a child process, because the pinned tree-sitter can abort the whole program.

When the parser enters error recovery with more than 65,535 unfinished tokens, a 16-bit counter overflows and the
heap is corrupted; Python cannot catch that. A token is at least one byte, so files below SMALL_BYTES cannot get
there and are not checked. The child is started once and reused, so the cost is a second parse of large files only.
"""

import atexit
import hashlib
import select
import subprocess
import sys
import threading
from typing import Dict, Optional, Tuple

SMALL_BYTES = 60_000
TIMEOUT = 20.0

_lock = threading.Lock()
_child: Optional[subprocess.Popen] = None
_seen: Dict[Tuple[str, bytes], bool] = {}


def parse_is_safe(lang: str, src: bytes) -> bool:
    """False when parsing `src` crashes or hangs the parser; callers skip the file and report it."""
    if len(src) < SMALL_BYTES:
        return True
    key = (lang, hashlib.blake2b(src).digest())
    with _lock:
        if key not in _seen:
            # A worker damaged by an earlier file may fail on a good one, so a failure is confirmed in a fresh one.
            _seen[key] = _try(lang, src) or _try(lang, src)
        return _seen[key]


def _try(lang: str, src: bytes) -> bool:
    global _child
    if _child is None:
        _child = subprocess.Popen(
            [sys.executable, __file__], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
    try:
        _child.stdin.write(f"{lang} {len(src)}\n".encode() + src)
        _child.stdin.flush()
        ready, _, _ = select.select([_child.stdout], [], [], TIMEOUT)
        if ready and _child.stdout.readline() == b"ok\n":
            return True
    except OSError:
        pass
    _stop()
    return False


def _stop() -> None:
    global _child
    child, _child = _child, None
    if child is not None:
        child.kill()
        child.wait()
        for pipe in (child.stdin, child.stdout):
            try:
                pipe.close()
            except OSError:  # unsent bytes for a child that is gone
                pass


atexit.register(_stop)


def _serve() -> None:
    from tree_sitter_languages import get_parser

    try:  # an expected crash here should not leave a core dump
        import ctypes

        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE
    except (AttributeError, OSError):
        pass
    while header := sys.stdin.buffer.readline():
        lang, size = header.split()
        tree = get_parser(lang.decode()).parse(sys.stdin.buffer.read(int(size)))
        del tree  # the damage often shows only when the tree is freed
        sys.stdout.write("ok\n")
        sys.stdout.flush()


if __name__ == "__main__":
    _serve()
