#!/usr/bin/env python3
"""Thin launcher for pre_bash_guard implementation hosted in _pre_bash_core.py.

The implementation lives in _pre_bash_core.py so Python loads a cached .pyc
instead of recompiling the hook on every Bash PreToolUse invocation.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

try:
    import _pre_bash_core as _impl
except Exception:
    if __name__ == "__main__":
        print("{}")
        raise SystemExit(0)
    raise

globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})


def build_wrapped_command(cmd):
    _impl.OUT_DIR = OUT_DIR
    return _impl.build_wrapped_command(cmd)


if __name__ == "__main__":
    raise SystemExit(_impl.main())
