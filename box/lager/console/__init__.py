# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
DUT console capture: an always-readable, multi-reader copy of a device's
console output, with timestamps and cursors.

- :mod:`.buffer`   -- the bounded line buffer and its cursors
- :mod:`.capture`  -- the reader thread for one console, its pause and write leases
- :mod:`.registry` -- the running captures in the box HTTP server

Served at ``/console`` on :9000 (:mod:`lager.http_handlers.console`); read
from a script with ``Net.get(name, NetType.UART).console``.
"""
