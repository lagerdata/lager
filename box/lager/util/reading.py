# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The number in an instrument read, for getters that print and return it.

Several module-level and driver getters (``lager.power.supply.voltage(net)``,
a supply driver's ``ocp()``, ``lager.power.solar.voc(net)``) print what the
instrument answered. That can be a number, a string with a unit (``"3.3 V"``)
or a placeholder (``"n/a"``). They also return :func:`reading` of it, so a
script gets the number it saw printed instead of ``None``.
"""
from __future__ import annotations

import re
from typing import Any, Optional

_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def reading(value: Any) -> Optional[float]:
    """``value`` as a float, or ``None`` when it holds no number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = _NUMBER.search(str(value))
    return float(match.group(0)) if match else None
