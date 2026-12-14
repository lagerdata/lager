# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""``lager supply`` setpoint and protection-limit validation must refuse NaN.

``float('nan')`` compares false against every bound, so ``nan`` slipped past
the negative check, the OVP/OCP-below-setpoint check and the upper limits,
and reached the confirmation prompt ("Set voltage to nan V?") and the box.
"""
import math
import unittest

import click

from cli.core.net_helpers import (
    parse_value_with_negatives,
    validate_positive_parameters,
)


class ParseValueFiniteTests(unittest.TestCase):

    def test_nan_rejected(self):
        for text in ('nan', 'NaN', '--nan'):
            with self.subTest(text=text):
                with self.assertRaises(click.BadParameter):
                    parse_value_with_negatives(None, None, text)

    def test_infinity_rejected(self):
        for text in ('inf', '-inf', 'infinity', '--inf'):
            with self.subTest(text=text):
                with self.assertRaises(click.BadParameter):
                    parse_value_with_negatives(None, None, text)

    def test_finite_values_still_parse(self):
        self.assertEqual(parse_value_with_negatives(None, None, '3.3'), 3.3)
        self.assertEqual(parse_value_with_negatives(None, None, '--0.05'), -0.05)
        self.assertIsNone(parse_value_with_negatives(None, None, None))


class ValidatePositiveFiniteTests(unittest.TestCase):

    def test_nan_protection_limit_rejected(self):
        # --ovp/--ocp are click.FLOAT, which accepts "nan".
        for name in ('ovp', 'ocp', 'voltage', 'current'):
            with self.subTest(name=name):
                with self.assertRaises(click.BadParameter):
                    validate_positive_parameters(**{name: math.nan})

    def test_valid_values_pass(self):
        validate_positive_parameters(voltage=3.3, ocp=0.5, ovp=5.5, current=None)

    def test_negative_still_rejected(self):
        with self.assertRaises(click.BadParameter):
            validate_positive_parameters(voltage=-1.0)

    def test_negative_message_names_the_unit(self):
        # Voltage and OVP are volts; current and OCP are amps.
        for name, unit in (('voltage', 'V'), ('ovp', 'V'),
                           ('current', 'A'), ('ocp', 'A')):
            with self.subTest(name=name):
                with self.assertRaises(click.BadParameter) as ctx:
                    validate_positive_parameters(**{name: -1.5})
                self.assertIn(f'must be positive, got -1.5{unit}',
                              ctx.exception.message)


if __name__ == '__main__':
    unittest.main()
