# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

import os
import sys
import pickle
import enum
import traceback
import re
import json
import yaml

from lager.log import log
from lager.exceptions import (
    LagerDeviceConnectionError,
    LagerDeviceNotSupportedError,
    LagerBoxConnectionError,
    LagerTestingFailure,
    LagerTestingSuccess,
    LagerBackendError,
)

#: The exit status of a script ended by an uncaught bench fault. The CLI's
#: ``cli.exit_codes.BENCH_FAULT``; the two must agree.
BENCH_FAULT_EXIT = 12

#: The exit status of a script ended by an uncaught refusal: the box's bench
#: policy, or a net's safety limits, refused what the script asked for. The
#: CLI's ``cli.exit_codes.POLICY_DENIED``; the two must agree.
POLICY_DENIED_EXIT = 11

#: The ``reason`` a safety-limit refusal carries (``lager.safety``).
_SAFETY_REASON_PREFIX = 'safety_'

__all__ = [
    # Enums
    'Interface',
    'Transport',
    'OutputEncoders',
    # Exception handling
    'lager_excepthook',
    'restore_excepthook',
    'install_excepthook',
    # Output
    'output',
    # File classes
    'Hexfile',
    'Binfile',
    # Utility functions
    'read_adc',
    'get_available_instruments',
    'get_saved_nets',
    # Constants
    'LAGER_HOST',
]

Interface = enum.Enum(
    value='Interface',
    names=[
        ('ftdi', 1),
        ('cmsisdap', 2),
        ('jlink', 3),
        ('xds110', 4),
        ('stlink', 5),
        ('stlink-dap', 6),
        ('stlink_dap', 6),
    ]
)

class Transport(enum.Enum):
    swd = 1
    jtag = 2
    hla_swd = 3

def lager_excepthook(etype, value, tb):
    """
        Custom exception printer so users get nice tracebacks without
        weird temporary filenames and paths.

        An uncaught :class:`~lager.exceptions.LagerBackendError` whose
        ``bench_fault`` is true (an instrument or probe failed) then ends the
        process with exit 12 instead of Python's 1, so a caller can tell a
        broken bench from a failed test. An uncaught refusal, by the bench
        policy or by a net's safety limits, ends it with exit 11. Every other
        exception, an ``AssertionError`` included, still exits 1.
    """
    _print_traceback(etype, value, tb)
    refusal = policy_refusal(value)
    if refusal is not None:
        _exit_policy_denied(refusal)
    if is_bench_fault(value):
        _exit_bench_fault(value)


def policy_refusal(exc):
    """The refusal body if ``exc`` is a policy or safety-limit refusal, else None.

    That is a :class:`lager.policy.PolicyDenied`, an exception from
    :mod:`lager.safety` whose ``as_dict()`` reason starts with ``safety_``,
    or an ``/invoke`` error reply carrying either reason. The body always has
    ``reason`` and ``error``.
    """
    try:
        body = None
        as_dict = getattr(exc, 'as_dict', None)
        if callable(as_dict):
            body = as_dict()
        if not isinstance(body, dict):
            body = getattr(exc, 'payload', None)
        if not isinstance(body, dict):
            return None
        reason = body.get('reason')
        if not isinstance(reason, str):
            return None
        if reason != 'policy_denied' and not reason.startswith(_SAFETY_REASON_PREFIX):
            return None
        body = dict(body)
        body.setdefault('error', str(exc))
        return body
    except Exception:  # pylint: disable=broad-except
        return None


def is_bench_fault(exc):
    """Is ``exc`` an instrument or probe failure (exit 12 when uncaught)?"""
    if not isinstance(exc, LagerBackendError):
        return False
    try:
        return bool(exc.bench_fault)
    except Exception:  # pylint: disable=broad-except
        return False


def _exit_bench_fault(exc):
    """End the process with ``BENCH_FAULT_EXIT``, as a normal exit would end.

    An excepthook cannot choose the exit status: Python exits 1 after it
    returns. So this finishes the shutdown itself, in the interpreter's own
    order -- wait for non-daemon threads, then run the atexit handlers -- and
    leaves with ``os._exit``. ``finally`` blocks and ``with`` exits already ran
    while the exception unwound, before this hook was called.

    A CLI command that runs a box script (``LAGER_COMMAND_DATA`` set) also gets
    one JSON line on stderr naming the instrument, for its error envelope.
    """
    fault = {
        'type': type(exc).__name__,
        'error': str(exc),
        'instrument': getattr(exc, 'device', None),
        'backend': getattr(exc, 'backend', None),
    }
    _exit_with(BENCH_FAULT_EXIT, 'bench_fault', fault)


def _exit_policy_denied(body):
    """End the process with ``POLICY_DENIED_EXIT``, as a normal exit would end.

    The same shutdown as :func:`_exit_bench_fault`. A CLI command that runs a
    box script gets one ``{"policy_denied": {...}}`` line on stderr naming
    the rule, for its error envelope.
    """
    _exit_with(POLICY_DENIED_EXIT, 'policy_denied', body)


def _exit_with(code, key, body):
    if os.environ.get('LAGER_COMMAND_DATA') is not None:
        try:
            sys.stderr.write(json.dumps({key: body}, default=str) + '\n')
        except Exception:  # pylint: disable=broad-except
            pass
    for step in (_flush_stdio, _join_threads, _run_atexit, _flush_stdio):
        try:
            step()
        except Exception:  # pylint: disable=broad-except
            pass
    os._exit(code)


def _flush_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # pylint: disable=broad-except
            pass


def _join_threads():
    import threading
    shutdown = getattr(threading, '_shutdown', None)
    if shutdown is not None:
        shutdown()


def _run_atexit():
    import atexit
    run = getattr(atexit, '_run_exitfuncs', None)
    if run is not None:
        run()


def _print_traceback(etype, value, tb):
    """Print the traceback with the script's temporary paths rewritten."""
    error_lines = traceback.format_exception(etype, value, tb)

    # LAGER_HOST_MODULE_FOLDER is set by `lager python`, which is what the path
    # rewriting below is for. Anything else that execs a script into the
    # container (an external test runner, `docker exec python3 ...`) leaves it
    # unset — and reading it with [] made the excepthook itself raise KeyError.
    # Python then prints "Error in sys.excepthook:" plus a traceback from inside
    # lager, and only then the user's actual exception, so a one-line
    # ModuleNotFoundError arrived buried under a stack trace pointing at lager
    # internals. With no host paths to rewrite, print the traceback as-is.
    module_folder = os.environ.get('LAGER_HOST_MODULE_FOLDER')
    if module_folder is None:
        for line in error_lines:
            print(line, end='')
        return

    if module_folder == '/tmp':
        # We are just running a standalone script
        regex = re.compile(r'\A(\s*File \")tmp[a-zA-Z0-9_-]+.py(\",.*)')
        for line in error_lines:
            print(regex.sub(r'\1script.py\2', line, 1), end='')
    else:
        # We are running a module
        regex = re.compile(rf'\A(\s*File \"){module_folder}/(.*)(\",.*)')
        for line in error_lines:
            print(regex.sub(r'\1\2\3', line, 1), end='')

def restore_excepthook():
    sys.excepthook = sys.__excepthook__

def install_excepthook():
    sys.excepthook = lager_excepthook

if not os.getenv('LAGER_PRESERVE_EXCEPTHOOK'):
    install_excepthook()

class OutputEncoders(enum.IntEnum):
    Raw = enum.auto()
    Pickle = enum.auto()
    JSON = enum.auto()
    YAML = enum.auto()


def output(obj, encoder=OutputEncoders.Pickle):
    """
        Output an arbitrary object
    """
    if encoder == OutputEncoders.Raw:
        try:
            memoryview(obj).release()
        except TypeError as exc:
            raise RuntimeError('Raw encoding requires a byteslike object') from exc
        encoded = obj
    elif encoder == OutputEncoders.Pickle:
        encoded = pickle.dumps(obj, protocol=4, fix_imports=False)
    elif encoder == OutputEncoders.JSON:
        encoded = json.dumps(obj).encode()
    elif encoder == OutputEncoders.YAML:
        encoded = yaml.dump(obj, encoding='utf-8')

    with open(os.getenv('LAGER_OUTPUT_CHANNEL'), 'ab') as file:
        file.write(f"{encoder} {len(encoded)} ".encode())
        file.write(encoded)

LAGER_HOST = os.environ.get("LAGER_HOST")

class Hexfile:
    def __init__(self, path):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        self.path = path

class Binfile:
    def __init__(self, path, address):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        self.path = path
        self.address = address



def read_adc(kind="T7", interface="AIN0"):
    """Read one AIN from a T-series LabJack over LJM.

    `kind` must name a device type explicitly. Passing "ANY" fails with
    LJME_U3_NOT_SUPPORTED_BY_LJM (1243) on any box that also has a U3
    attached: LJM does not support the UD series and refuses to enumerate
    past it rather than ignoring it. The U3 is driven by the Exodriver
    instead -- see lager.io.labjack_ud_handle.
    """
    # Through the handle module, which hands a Mac Box's LJM its data files.
    from lager.io.labjack_handle import ljm, _LJM_ERR
    if ljm is None:
        raise RuntimeError(f"LabJack LJM library not available: {_LJM_ERR}")
    handle = None
    try:
        handle = ljm.openS(kind, "ANY", "ANY")
        return ljm.eReadName(handle, interface)
    finally:
        if handle is not None:
            try:
                ljm.close(handle)
            except Exception:
                pass

def get_available_instruments():
    with open('/etc/lager/available_instruments.json') as f:
        return json.load(f)

def get_saved_nets():
    with open('/etc/lager/saved_nets.json') as f:
        return json.load(f)
