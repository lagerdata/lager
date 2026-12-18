# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Run at startup by the script a `lager python` job starts.

Python imports a module called ``sitecustomize`` at startup if it finds one.
The executor puts this directory first on the script's PYTHONPATH and sets
``LAGER_SIGINT_DEBOUNCE=1`` (a job started with
``--env LAGER_SIGINT_DEBOUNCE=0`` keeps the interpreter's handler). This
file then does one thing: it makes a second SIGINT that arrives within
``WINDOW_S`` of the first do nothing.

Why: the box stops a job with SIGINT, so that the script's ``finally``
blocks run. The signal reaches the script through GNU ``timeout``, which
wraps every job -- at a ``--timeout`` deadline, and when the executor
signals the wrapper because the client went away. ``timeout`` sends it to
the script's pid and then to its process group, and the script is in both,
so it gets SIGINT twice within microseconds (measured at the C level on
coreutils 9.1, the box image, and 9.10). CPython usually folds the pair
into one KeyboardInterrupt, but not always; when the second lands after the
first was raised, it raises again inside the script's ``finally`` and cuts
the teardown short.

The handler stays the interpreter's own for everything else: the first
SIGINT raises KeyboardInterrupt exactly as before, and one more than
``WINDOW_S`` later raises again. It is also bound as
``signal.default_int_handler``, because ``asyncio.run`` (and trio) install
their own Ctrl-C handling only when the current handler *is*
``signal.default_int_handler``. A script that installs its own SIGINT
handler replaces this one, as it would replace the default.

The flag is removed once read, so Python processes the script starts do not
install it: they are signalled through the process group only, once.

After that, this file loads the next ``sitecustomize`` on the path, if any
(the hostlink one on a macOS box), so that putting this directory first
hides nothing.
"""
import os
import sys

WINDOW_S = 1.0
FLAG = "LAGER_SIGINT_DEBOUNCE"


def _install_debounce():
    # _signal, not signal: `import signal` pulls in enum and functools, which
    # every script would then pay for at startup.
    import _signal
    import time

    interpreter_handler = _signal.default_int_handler
    if _signal.getsignal(_signal.SIGINT) is not interpreter_handler:
        return  # SIGINT ignored or already handled by someone: leave it
    last: list = [None]

    def default_int_handler(signum, frame):
        now = time.monotonic()
        if last[0] is not None and now - last[0] < WINDOW_S:
            return
        last[0] = now
        interpreter_handler(signum, frame)  # raises KeyboardInterrupt

    default_int_handler.__doc__ = interpreter_handler.__doc__
    _signal.signal(_signal.SIGINT, default_int_handler)
    # `signal` copies this name from _signal when it is first imported.
    _signal.default_int_handler = default_int_handler
    if "signal" in sys.modules:
        sys.modules["signal"].default_int_handler = default_int_handler


def _load_next_sitecustomize(here):
    rest = [p for p in sys.path if os.path.abspath(p or os.curdir) != here]
    # Look before importing importlib: most boxes have no other
    # sitecustomize, and a script should not pay for the machinery.
    if not any(os.path.isfile(os.path.join(p or os.curdir, "sitecustomize.py"))
               or os.path.isdir(os.path.join(p or os.curdir, "sitecustomize"))
               for p in rest):
        return
    import importlib.machinery
    import importlib.util

    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


def _main():
    here = os.path.dirname(os.path.abspath(__file__))
    if os.environ.pop(FLAG, None) == "1":
        try:
            _install_debounce()
        except Exception:  # noqa: BLE001 - never stop a script from starting
            pass
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != here]
    try:
        _load_next_sitecustomize(here)
    except Exception:  # noqa: BLE001 - as if Python had imported it itself
        import traceback
        traceback.print_exc()


_main()
