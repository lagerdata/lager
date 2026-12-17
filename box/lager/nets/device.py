# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

import contextlib
import json
import threading
import time

import requests
from lager.instrument_wrappers.visa_enum import EnumEncoder
from lager.instrument_wrappers import rigol_mso5000_defines
from lager.instrument_wrappers import rigol_dm3000_defines
from .constants import HARDWARE_PORT
from lager.exceptions import LagerBackendError

ALL_ENUMS = (
    rigol_mso5000_defines,
    rigol_dm3000_defines,
)

# Create a session with connection pooling for better concurrent handling
_session = requests.Session()
# Configure connection pool to handle more concurrent requests
adapter = requests.adapters.HTTPAdapter(
    pool_connections=20,  # Number of connection pools to cache
    pool_maxsize=20,      # Maximum connections per pool
    max_retries=0         # No automatic retries (let caller handle)
)
_session.mount('http://', adapter)

class ConnectionFailed(LagerBackendError):
    """Raised when hardware_service (:8080/invoke) can't be reached.

    Usually raised bare (``raise ConnectionFailed from exc``); ``__str__``
    falls back to the cause so messages built with ``f'... {e}'`` never
    end empty.

    A :class:`~lager.exceptions.LagerBackendError` and a bench fault: the
    box's instrument service is down.
    """
    def __init__(self, *args):
        # Not LagerBackendError.__init__, which needs a message: this is
        # mostly raised with none.
        Exception.__init__(self, *args)
        self.device = None
        self.backend = None

    def __str__(self):
        text = super().__str__().strip()
        if text:
            return text
        cause = self.__cause__ or self.__context__
        if cause is not None:
            cause_text = str(cause).strip() or type(cause).__name__
            return f"hardware service did not respond ({cause_text})"
        return "hardware service did not respond"


#: The ``reason`` hardware_service gives a refusal by the net's safety
#: limits (``lager.safety``). Such a refusal is the script asking for
#: something the bench forbids, not a failure of the bench.
_SAFETY_REASON_PREFIX = 'safety_'


class DeviceError(LagerBackendError):
    """Error response from hardware_service's /invoke.

    Stringifies to the response's one-line 'error' field so user-facing
    messages stay readable; the box-side traceback stays available on
    ``.details`` for logs instead of being dumped at the user.

    A :class:`~lager.exceptions.LagerBackendError`. It is a bench fault
    unless the reply is a safety-limit refusal (see :attr:`bench_fault`).
    """
    def __init__(self, payload):
        # Not LagerBackendError.__init__: the payload is a dict or bytes, and
        # ``args[0]`` stays the payload as before.
        Exception.__init__(self, payload)
        self.payload = payload
        self.device = None
        self.backend = None

    @property
    def bench_fault(self):
        """False for a safety-limit refusal; True for every other error."""
        if isinstance(self.payload, dict):
            reason = self.payload.get('reason')
            if isinstance(reason, str) and reason.startswith(_SAFETY_REASON_PREFIX):
                return False
        return True

    @property
    def details(self):
        if isinstance(self.payload, dict):
            return self.payload.get('details')
        return None

    def __str__(self):
        payload = self.payload
        if isinstance(payload, dict):
            error = payload.get('error')
            if error:
                return str(error)
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8', 'replace')
        return str(payload)


def describe_error(exc: Exception) -> str:
    """Human-readable description of an exception that may stringify empty.

    ``ConnectionFailed`` is raised bare (``raise ConnectionFailed from exc``),
    so ``str(exc)`` is '' and messages built with ``f'... {e}'`` end with
    nothing — e.g. the supply TUI's 'Hardware service unreachable: '. Fall
    back to the cause chain, then to the exception class names, so the user
    always sees WHAT failed (timeout vs refused vs device error).
    """
    text = str(exc).strip()
    cause = exc.__cause__ or exc.__context__
    if not text and cause is not None:
        text = str(cause).strip() or type(cause).__name__
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


# Per-thread limits for every Device call made inside ``call_limits``.
_limits = threading.local()


def lock_wait_within(remaining):
    """The lock wait to ask for when the HTTP call itself has ``remaining`` s.

    Shorter than the HTTP timeout, so hardware_service's "device-busy" 503
    gets back before the caller gives up. With the two equal the client
    always timed out first, and a held lock read as a dead instrument.
    """
    return max(remaining * 0.8, 0.05)


@contextlib.contextmanager
def call_limits(deadline):
    """Bound every ``Device`` call this thread makes to an absolute deadline.

    For a caller with a budget of its own -- the /nets/state sweep -- that runs
    code it does not control (a probe that builds its own ``Device``) and needs
    two things from it. Each call's HTTP timeout and its wait for the device
    lock (``lock_timeout_s``) are cut to the time left before ``deadline``, so
    a probe behind a lock that a previous, abandoned call still holds answers
    "busy" within the budget instead of queueing for the full lock wait. And
    the calls that failed are recorded, because the probes swallow every error
    and the caller otherwise cannot say why one came back empty.

    Yields a list the failures are appended to, in order. Nesting is not
    supported; the inner block replaces the outer one until it exits.

    Args:
        deadline: absolute ``time.monotonic()`` by which every call must end.
    """
    errors = []
    _limits.deadline = deadline
    _limits.errors = errors
    try:
        yield errors
    finally:
        _limits.deadline = None
        _limits.errors = None


def enum_decoder(obj):
    if '__enum__' in obj:
        cls, name = obj['__enum__']['type'], obj['__enum__']['value']
        for enum_holder in ALL_ENUMS:
            if hasattr(enum_holder, cls):
                return getattr(enum_holder, cls).from_cmd(name)

    return obj

class Device:
    #: Default per-request HTTP timeout for /invoke (seconds). Thermocouple
    #: reads take ~3s, so 10s is a safe margin for typical calls.
    DEFAULT_TIMEOUT = 10.0

    def __init__(self, device_name, net_info=None, timeout=None):
        self.device_name = device_name
        self.net_info = net_info
        # Callers that drive long-running device methods (gpio wait_for_level,
        # watt/energy-analyzer integration windows up to ~30s) must widen this
        # so the /invoke POST doesn't time out before the device method returns.
        self.timeout = timeout if timeout is not None else self.DEFAULT_TIMEOUT

    def invoke(self, func, *args, **kwargs):
        data = {
            'device': self.device_name,
            'function': func,
            'args': args,
            'kwargs': kwargs,
            'net_info': self.net_info,
        }
        timeout = self.timeout
        deadline = getattr(_limits, 'deadline', None)
        errors = getattr(_limits, 'errors', None)
        if deadline is not None:
            # Floor, not zero: requests treats 0 as "no timeout" on some paths,
            # and an already-spent budget should fail fast, not block forever.
            remaining = max(deadline - time.monotonic(), 0.05)
            timeout = min(timeout, remaining)
            data['lock_timeout_s'] = lock_wait_within(remaining)
        try:
            try:
                # Note: Using localhost since all services run in same container
                resp = _session.post(
                    f'http://localhost:{HARDWARE_PORT}/invoke',
                    headers={'Content-Type': 'application/json'},
                    data=json.dumps(data, cls=EnumEncoder),
                    timeout=timeout
                )
            except Exception as exc:
                raise ConnectionFailed from exc
            if not resp.ok:
                try:
                    payload = resp.json()
                except (ValueError, KeyError):
                    payload = resp.content
                if (resp.status_code == 403 and isinstance(payload, dict)
                        and payload.get('reason') == 'policy_denied'):
                    # The bench policy refused it: a decision, not a device
                    # fault. Raised as itself so a script can tell the two apart.
                    from lager.policy import PolicyDenied
                    raise PolicyDenied.from_dict(payload)
                raise DeviceError(payload)
        except (ConnectionFailed, DeviceError) as exc:
            if errors is not None:
                errors.append(exc)
            raise
        return json.loads(resp.content, object_hook=enum_decoder)

    def __getattr__(self, func):
        def wrapper(*args, **kwargs):
            return self.invoke(func, *args, **kwargs)
        return wrapper
