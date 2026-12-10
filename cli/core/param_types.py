# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    cli.core.param_types

    Custom click parameter types for the CLI.
"""
import collections
import math
import os
import re
import itertools
import click

def parse_finite(value) -> float:
    """
        ``float(value)``, refusing ``nan`` and ``inf`` with a ValueError.

        ``float()`` accepts both. NaN compares false against every bound, so it
        slips past any range check written as comparisons, and infinity is no
        duration, frequency or setpoint. For a site that reports a bad number
        its own way; click options use ``FiniteFloat`` or ``FiniteFloatRange``.
    """
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{value!r} is not a finite number")
    return parsed


def require_finite(value, name=None):
    """
        Return ``value`` unchanged, or raise a usage error (exit 2) when it is
        ``nan`` or infinite. ``None`` passes. ``name`` is the option or argument
        named in the error, such as ``'--timeout'``.
    """
    if value is not None and not math.isfinite(value):
        raise click.BadParameter(f"{value} is not a finite number.", param_hint=name)
    return value


class FiniteFloat(click.types.FloatParamType):
    """
        ``click.FLOAT`` that refuses ``nan`` and ``inf`` as a usage error.
    """

    def convert(self, value, param, ctx):
        parsed = super().convert(value, param, ctx)
        if not math.isfinite(parsed):
            self.fail(f"{value!r} is not a finite number.", param, ctx)
        return parsed

    def __repr__(self):
        return 'FINITE_FLOAT'


FINITE_FLOAT = FiniteFloat()


class FiniteFloatRange(click.FloatRange):
    """
        ``click.FloatRange`` that refuses ``nan`` and ``inf`` as a usage error.

        ``FloatRange`` alone passes ``nan`` through any bounds, and ``inf``
        through a range with no upper bound. Finite values behave exactly as
        they do with ``FloatRange``, including ``clamp``.
    """

    def convert(self, value, param, ctx):
        parsed = FINITE_FLOAT.convert(value, param, ctx)
        return super().convert(parsed, param, ctx)


class FiniteFloats(click.ParamType):
    """
        A fixed count of finite numbers separated by commas: ``0.59,0.41`` for
        ``FiniteFloats("X", "Y")``. The names are the metavar, and say what is
        missing when the count is wrong. Converts to a tuple of floats.
    """

    def __init__(self, *names):
        self.names = names
        self.name = ",".join(names)

    def get_metavar(self, param, ctx=None):
        return self.name

    def convert(self, value, param, ctx):
        if isinstance(value, tuple):
            return value
        parts = str(value).split(",")
        if len(parts) != len(self.names):
            self.fail(f"{value!r} is not {self.name}.", param, ctx)
        try:
            return tuple(parse_finite(part.strip()) for part in parts)
        except ValueError:
            self.fail(f"{value!r} is not {self.name} as finite numbers.", param, ctx)


class MemoryAddressType(click.ParamType):
    """
        Memory address integer parameter: decimal digits, or hex digits after
        ``0x``. A sign or an underscore is refused, so no negative address
        reaches the box.
    """
    name = 'memory address'

    def convert(self, value, param, ctx):
        value = value.strip().lower()
        if value.startswith('0x'):
            try:
                return parse_hex_digits(value)
            except ValueError:
                self.fail(f"{value} is not a valid hex integer", param, ctx)

        if not re.fullmatch(r'[0-9]+', value):
            self.fail(f"{value} is not a valid integer", param, ctx)
        return int(value, 10)

    def __repr__(self):
        return 'ADDR'

def parse_hex_digits(text, allow_prefix=True):
    """Hex digits with an optional ``0x`` prefix, as a non-negative int.

    ``int(text, 16)`` also takes a sign, underscores and surrounding
    whitespace, so "-1" became -1 and "1_0" became 0x10. Raises ValueError
    for anything but ``[0x]`` followed by hex digits.

    With ``allow_prefix=False`` the text must be bare hex digits, for a caller
    that has already removed one ``0x``: a second prefix ("0x0x10") is refused.
    """
    digits = text[2:] if allow_prefix and text[:2].lower() == '0x' else text
    if not re.fullmatch(r'[0-9a-fA-F]+', digits):
        raise ValueError(text)
    return int(digits, 16)


class HexParamType(click.ParamType):
    """
        Hexadecimal integer parameter: hex digits, optionally after ``0x``.
        A sign, an underscore or a space is refused.
    """
    name = 'hex'

    def convert(self, value, param, ctx):
        if isinstance(value, int):
            return value
        try:
            return parse_hex_digits(value)
        except ValueError:
            self.fail(f"{value} is not a valid hex integer", param, ctx)

    def __repr__(self):
        return 'HEX'


class ByteSizeType(click.ParamType):
    """
        Byte count parameter: decimal, ``0x`` hex, or decimal with a ``K`` or
        ``M`` suffix (1024-based, so ``2M`` is 2097152). Never zero. A sign or
        an underscore is refused.
    """
    name = 'byte size'

    _SUFFIXED = re.compile(r'^(\d+)\s*([km])(?:i?b)?$')
    _MULTIPLIER = {'k': 1 << 10, 'm': 1 << 20}

    def convert(self, value, param, ctx):
        if isinstance(value, int):
            size = value
        else:
            size = self._parse(str(value), param, ctx)
        if size <= 0:
            self.fail(f"{value} must be greater than 0", param, ctx)
        return size

    def _parse(self, value, param, ctx):
        text = value.strip().lower()
        if text.startswith('0x'):
            try:
                return parse_hex_digits(text)
            except ValueError:
                self.fail(f"{value} is not a valid hex integer", param, ctx)
        # ASCII digits only: str.isdigit() is also true for '²', which int()
        # then refuses with a ValueError instead of a usage error.
        if re.fullmatch(r'[0-9]+', text):
            return int(text, 10)
        match = self._SUFFIXED.match(text)
        if not match:
            self.fail(
                f"{value} is not a byte count: give a number, 0x hex, "
                f"or a K/M suffix such as 2M", param, ctx)
        return int(match.group(1)) * self._MULTIPLIER[match.group(2)]

    def __repr__(self):
        return 'BYTES'

def grouper(iterator, n):
    while chunk := list(itertools.islice(iterator, n)):
        yield chunk


class HexArrayType(click.ParamType):
    """
        Array of hexadecimal integers
    """
    name = 'hexarray'

    def convert(self, value, param, ctx):
        if len(value) % 2 != 0:
            self.fail(f"Value must contain an even number of hex digits", param, ctx)

        out = []
        for chunk in grouper(iter(value), 2):
            try:
                out.append(int(''.join(chunk), 16))
            except ValueError:
                self.fail(f"{value} is not a valid hex integer", param, ctx)

        return out

    def __repr__(self):
        return 'HEXARRAY'

class VarAssignmentType(click.ParamType):
    """
        Openocd variable parameter
    """
    name = 'FOO=BAR'

    def convert(self, value, param, ctx):
        parts = value.split('=')
        if len(parts) != 2:
            self.fail('Invalid assignment', param, ctx)

        return parts

    def __repr__(self):
        return 'VAR ASSIGNMENT'

class EnvVarType(click.ParamType):
    """
        Environment variable
    """
    name = 'FOO=BAR'
    regex = re.compile(r'\A[a-zA-Z_]{1,}[a-zA-Z0-9_]{0,}\Z')

    def convert(self, value, param, ctx):
        parts = value.split('=', maxsplit=1)
        if len(parts) != 2:
            self.fail('Invalid assignment', param, ctx)

        name = parts[0]
        if not self.regex.match(name):
            self.fail(f'Invalid environment variable name "{name}". Names must begin with a letter or underscore, and may only contain letters, underscores, and digits', param, ctx)

        return value

    def __repr__(self):
        return 'ENV VAR'

Binfile = collections.namedtuple('Binfile', ['path', 'address'])
class BinfileType(click.ParamType):
    """
        Type to represent a command line argument for a binfile (<path>,<address>)
    """
    envvar_list_splitter = os.path.pathsep
    name = 'binfile'

    def __init__(self, *args, exists=False, **kwargs):
        self.exists = exists
        super().__init__(*args, **kwargs)

    def convert(self, value, param, ctx):
        parts = value.rsplit(',', 1)
        if len(parts) != 2:
            self.fail(f'{value}. Syntax: --binfile <filename>,<address>', param, ctx)
        filename, address = parts
        path = click.Path(exists=self.exists).convert(filename, param, ctx)
        address = HexParamType().convert(address, param, ctx)

        return Binfile(path=path, address=address)

    def __repr__(self):
        return 'BINFILE'

CanFrame = collections.namedtuple('CanFrame', [
    'arbitration_id',
    'is_fd',
    'is_error_frame',
    'is_remote_frame',
    'is_extended_id',
    'data',
])

CanFilter = collections.namedtuple('CanFilter', [
    'can_id',
    'can_mask',
    'extended',
])

PortForwardSpecifier = collections.namedtuple('PortForwardSpecifier', [
    'src',
    'dst',
    'proto',
])

def parse_can_data(data_str):
    parts = data_str.split('.')
    return list(b''.join([bytes.fromhex(part) for part in parts]))

def parse_can2(value):
    arbitration_id, rest = value.split('#')
    arbitration_id = int(arbitration_id, 16)
    if rest == 'R':
        is_remote_frame = True
        data = None
    else:
        is_remote_frame = False
        data = parse_can_data(rest)
    return CanFrame(
        arbitration_id=arbitration_id,
        is_fd=False,
        is_error_frame=False,
        is_remote_frame=is_remote_frame,
        is_extended_id=False,
        data=data,
    )


def parse_canfd(value):
    arbitration_id, rest = value.split('##')
    arbitration_id = int(arbitration_id, 16)
    flags = int(rest[0:1], 16)
    data = parse_can_data(rest[1:])
    return CanFrame(
        arbitration_id=arbitration_id,
        is_fd=True,
        is_error_frame=False,
        is_remote_frame=False,
        is_extended_id=False,
        data=data,
        flags=flags,
    )

class CanFrameType(click.ParamType):
    """
        Type to represent a command line argument for a CAN frame
    """
    name = 'CANFrame'

    def convert(self, value, param, ctx):
        if '#' in value:
            return parse_can2(value)
        if '##' in value:
            return parse_canfd(value)
        raise ValueError('Invalid CAN frame.\nSee `lager canbus send --help` for format and examples.')

    def __repr__(self):
        return 'CAN_FRAME'


class CanFilterType(click.ParamType):
    """
        Type to represent a command line argument for a CAN filter
    """
    name = 'CANFilter'

    def convert(self, value, param, ctx):
        try:
            can_id, can_mask = value.split(':')
            if len(can_id) not in (3, 8):
                self.fail('Filter can_id must be 3 or 8 hexadecimal digits')
            extended = len(can_id) == 8
            can_id = int(can_id, 16)
            can_mask = int(can_mask, 16)
        except ValueError:
            self.fail('Invalid filter format.\nSee lager canbus dump --help')

        return CanFilter(can_id=can_id, can_mask=can_mask, extended=extended)

    def __repr__(self):
        return 'CAN_FILTER'

class ADCChannelType(click.ParamType):
    """
        Type to represent a command line argument for an ADC channel
    """
    name = 'CHANNEL'

    SPECIAL = ('VTREF', 'VIO')
    def convert(self, value, param, ctx):
        if value in self.SPECIAL:
            return value
        if '-' in value:
            start, end = value.split('-', 1)
            start = int(start, 10)
            end = int(end, 10)
            if start < 0 or start > 5:
                self.fail('Range start must be 0-5')
            if end < 0 or end > 5:
                self.fail('Range end must be 0-5')
            if end <= start:
                self.fail('Range start must be before range end')
            return {'start': start, 'end': end}
        value = int(value, 10)
        if value < 0 or value > 5:
            self.fail('Read channel must be 0-5')
        return {'channel': value}

    def __repr__(self):
        return 'ADC_CHANNEL'


class CanbusRange(click.ParamType):
    """
        Type to represent a command line argument for a CAN interface range
    """
    name = 'CANRange'

    def convert(self, value, param, ctx):
        output = []
        for part in value.split(','):
            rangevals = part.split('-')
            if len(rangevals) == 1:
                output.append(int(rangevals[0]))
            elif len(rangevals) == 2:
                start = int(rangevals[0], 10)
                end = int(rangevals[1], 10) + 1
                output.extend(range(start, end))
            else:
                self.fail(f'Invalid range {part}')

        return sorted(set(output))

    def __repr__(self):
        return 'CAN_RANGE'


class PortForwardType(click.ParamType):
    """
        Port forward specifier
    """
    name = 'PORT'
    regex = re.compile(r'\A([0-9]+)(:[0-9]+)?(/[a-z]+)?\Z')
    RESERVED = [2331, 3333, 4444, 8081, 5555, 8888]

    def convert(self, value, param, ctx):
        match = self.regex.search(value)
        if not match:
            self.fail(f'Invalid port specifier "{value}".', param, ctx)

        source = int(match[1], 10)
        if source in self.RESERVED:
            self.fail(f'Port {source} is reserved for internal use on the box.', param, ctx)

        if match[2]:
            dest = int(match[2][1:], 10)
        else:
            dest = source

        if match[3]:
            protocol = match[3][1:]
        else:
            protocol = None

        return PortForwardSpecifier(source, dest, protocol)

    def __repr__(self):
        return 'PORT FORWARD'


class NetworkParamType(click.ParamType):
    """
        An IPv4 or IPv6 network in CIDR form (a bare address is a /32 or
        /128), normalised to its network address: ``10.1.2.3/16`` becomes
        ``10.1.0.0/16``. Anything else is a usage error.
    """
    name = 'CIDR'

    def convert(self, value, param, ctx):
        import ipaddress
        if not isinstance(value, str) or not value or value != value.strip():
            self.fail(f'{value!r} is not an IP address or network in CIDR form.', param, ctx)
        try:
            return str(ipaddress.ip_network(value, strict=False))
        except ValueError:
            self.fail(f'{value!r} is not an IP address or network in CIDR form '
                      '(for example 192.168.1.0/24 or fd00::/8).', param, ctx)

    def __repr__(self):
        return 'CIDR'
