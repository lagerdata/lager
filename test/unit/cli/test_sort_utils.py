# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
``natural_sort_key`` orders the box list (``lager boxes``, ``lager logs``),
the devenv command list and the net TUI. It had no test.
"""

import unittest

from cli.sort_utils import natural_sort_key


class NaturalSortKeyTests(unittest.TestCase):

    def test_numbers_compare_as_numbers(self):
        names = ['BOX10', 'BOX2', 'BOX1', 'BOX7']
        self.assertEqual(sorted(names, key=natural_sort_key),
                         ['BOX1', 'BOX2', 'BOX7', 'BOX10'])

    def test_letters_compare_without_case(self):
        names = ['beta', 'Alpha', 'gamma', 'Delta']
        self.assertEqual(sorted(names, key=natural_sort_key),
                         ['Alpha', 'beta', 'Delta', 'gamma'])

    def test_case_and_numbers_together(self):
        names = ['adc10', 'ADC2', 'adc1']
        self.assertEqual(sorted(names, key=natural_sort_key),
                         ['adc1', 'ADC2', 'adc10'])

    def test_every_number_run_counts(self):
        names = ['net1-10', 'net1-9', 'net10-1', 'net2-1']
        self.assertEqual(sorted(names, key=natural_sort_key),
                         ['net1-9', 'net1-10', 'net2-1', 'net10-1'])

    def test_leading_digits_and_letters_mix_without_error(self):
        # Text and numbers alternate in the key from the same position for
        # every name, so a name starting with a digit never compares an int
        # with a str.
        names = ['box', '10box', '2box', 'box2', '']
        self.assertEqual(sorted(names, key=natural_sort_key),
                         ['', '2box', '10box', 'box', 'box2'])

    def test_superscript_digits_are_text(self):
        # str.isdigit() is true for '²', but int() refuses it and the
        # number pattern does not match it, so it must stay text.
        names = ['i2c', 'i²c', 'a1²', 'a1b']
        self.assertEqual(sorted(names, key=natural_sort_key),
                         ['a1b', 'a1²', 'i2c', 'i²c'])
        self.assertEqual(natural_sort_key('²'), ['²'])


if __name__ == '__main__':
    unittest.main()
