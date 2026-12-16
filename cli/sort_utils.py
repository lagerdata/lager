# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.sort_utils

    Natural sorting utilities for human-friendly ordering.
    Makes "BOX7" sort before "BOX10" instead of after.
"""
import re


def natural_sort_key(text):
    """
    Convert a string into a list of mixed strings and integers for natural sorting.
    This makes "BOX7" come before "BOX10" instead of alphabetical order.

    Examples:
        "BOX1"  -> ["box", 1, ""]
        "BOX10" -> ["box", 10, ""]
        "adc2"  -> ["adc", 2, ""]
    """
    # re.split with a capture group puts the digit runs at odd indexes.
    # str.isdigit() is no test for that: it is true for '²', which int()
    # refuses and which the pattern leaves in the text parts.
    return [int(c) if i % 2 else c.lower()
            for i, c in enumerate(re.split(r'(\d+)', text))]
