# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager.spi.commands

Commands for SPI (Serial Peripheral Interface) communication.

SPI is a synchronous serial communication protocol using:
- SCLK: Serial Clock
- MOSI: Master Out Slave In
- MISO: Master In Slave Out
- CS: Chip Select

This module provides CLI commands for SPI operations via LabJack T7
(with future support for Aardvark and FTDI adapters).
"""
from __future__ import annotations

import json
import re
from typing import List, Optional

import click
from texttable import Texttable

from ...core.net_group import NetGroupHelpMixin
from ...core.param_types import parse_hex_digits
from ...core.net_helpers import resolve_box, resolve_box_locked, fetch_nets, post_net_command
from ...context import get_default_net
from ...errors import net_not_specified_error

SPI_ROLE = "spi"


# Custom group class to handle --box after netname
class SPIGroup(NetGroupHelpMixin, click.Group):
    """
    Custom Click Group that allows --box option after NETNAME argument
    when no subcommand is invoked.

    This fixes: lager spi spi1 --box DEMO
    """

    def parse_args(self, ctx, args):
        # Check if we have a pattern like: NETNAME --box VALUE (no subcommand)
        # We need to extract --box from args if it appears after what looks like a netname
        if args and len(args) >= 3:
            # Check if first arg doesn't start with - (it's the netname)
            # and second arg is --box
            if not args[0].startswith('-') and args[1] == '--box':
                # Reorder: move --box VALUE before NETNAME
                netname = args[0]
                box_flag = args[1]
                box_value = args[2]
                rest = args[3:]
                args = [box_flag, box_value, netname] + rest

        return super().parse_args(ctx, args)


# ---------- helpers ----------

def _resolve_box_with_name(ctx, box):
    """
    Resolve box parameter to IP address and acquire an ephemeral lock.
    Returns tuple of (ip_address, box_name) where box_name is used for username lookup.
    """
    from ...box_storage import get_box_name_by_ip

    resolved_ip = resolve_box_locked(ctx, box, 'spi')

    if box and not box.replace('.', '').isdigit():
        resolved_name = box
    else:
        resolved_name = get_box_name_by_ip(resolved_ip)

    return (resolved_ip, resolved_name)


def _fetch_spi_nets(ctx: click.Context, box_ip: str) -> list[dict]:
    """Fetch SPI nets from the box (:9000/nets/list), filtered by role."""
    return [n for n in fetch_nets(box_ip) if n.get("role") == SPI_ROLE]


def _list_spi_nets(ctx, box):
    """List all SPI nets on the box."""
    return _fetch_spi_nets(ctx, box)


def _get_spi_net(ctx, box, netname):
    """Get a specific SPI net by name."""
    nets = _list_spi_nets(ctx, box)
    for net in nets:
        if net.get("name") == netname:
            return net
    return None


def _parse_frequency(freq_str: str) -> int:
    """
    Parse frequency string with optional suffix.

    Supports:
    - Plain numbers: "1000000" -> 1000000
    - Hz suffix: "1000000hz" -> 1000000
    - k suffix: "1000k" -> 1000000
    - K suffix: "1000K" -> 1000000
    - M suffix: "1M" -> 1000000
    - m suffix: "1m" -> 1000000

    Returns:
        Frequency in Hz as integer
    """
    freq_str = freq_str.strip().lower()

    # Remove optional 'hz' suffix
    if freq_str.endswith('hz'):
        freq_str = freq_str[:-2]

    # Handle multiplier suffixes
    multiplier = 1
    if freq_str.endswith('m'):
        multiplier = 1_000_000
        freq_str = freq_str[:-1]
    elif freq_str.endswith('k'):
        multiplier = 1_000
        freq_str = freq_str[:-1]

    try:
        base_value = float(freq_str)
        result = int(base_value * multiplier)
    except (ValueError, OverflowError):
        raise click.BadParameter(
            f"Invalid frequency '{freq_str}'. Use numeric value with optional suffix "
            f"(e.g., '1000000', '1M', '500k', '1000000hz')"
        )

    if result <= 0:
        raise click.BadParameter("Frequency must be a positive value")

    return result


def _hex_int(text: str) -> int:
    """Hex digits only, after the caller has removed any ``0x`` prefix.

    ``int()`` also takes a sign, underscores and surrounding whitespace, so
    "0x1_2" would be sent as 0x12 and a run would split around the "_".
    """
    if text[:2].lower() == '0x':
        raise ValueError(text)
    return parse_hex_digits(text)


def _parse_hex_data(data_str: str, word_size: int = None) -> List[int]:
    """
    Parse hex data string into list of values.

    Supports:
    - "0x9f" -> [0x9f]
    - "0x9f01" -> [0x9f, 0x01] (8-bit), [0x9f01] (16-bit or unspecified)
    - "0x12345678" -> [0x1234, 0x5678] (16-bit), [0x12345678] (32-bit)
    - "9f 01 02" -> [0x9f, 0x01, 0x02]
    - "9f,01,02" -> [0x9f, 0x01, 0x02]
    - "0x1234 0x5678" -> [0x1234, 0x5678] (for 16-bit word size)

    When word_size is None (no --word-size and the net's saved word size is
    unknown), continuous hex strings are parsed as a single value. With a
    word size of 8, 16 or 32, a run is split into words of that many hex
    digits, padded on the left; callers pass the net's saved word size when
    --word-size is absent. A run at most one digit longer than a word that
    does not fit in one word is refused rather than split ("0x1FF" for
    8-bit); a longer run is split ("0x1FFF" -> [0x1F, 0xFF]).

    Args:
        data_str: Hex string to parse
        word_size: Word size in bits (8, 16, or 32), or None if not specified.

    Returns:
        List of word values as integers
    """
    data_str = data_str.strip()

    # Determine max value based on word size
    if word_size is not None:
        max_value = (1 << word_size) - 1  # 0xFF for 8-bit, 0xFFFF for 16-bit, etc.
        hex_digits_per_word = word_size // 4  # 2 for 8-bit, 4 for 16-bit, 8 for 32-bit
    else:
        max_value = None  # No range check -- validated on box side
        hex_digits_per_word = None

    # Check if data has separators (spaces, commas, colons)
    has_separators = bool(re.search(r'[\s,:\-]', data_str))

    if has_separators:
        # Split by separators - each part is a separate word
        parts = re.split(r'[\s,:\-]+', data_str)
        parts = [p.strip() for p in parts if p.strip()]

        result = []
        for part in parts:
            # Remove 0x prefix if present
            if part.lower().startswith('0x'):
                part = part[2:]

            try:
                value = _hex_int(part)
                if max_value is not None and value > max_value:
                    raise click.BadParameter(
                        f"Hex value '0x{part}' exceeds {word_size}-bit range "
                        f"(max 0x{max_value:X})"
                    )
                result.append(value)
            except ValueError:
                raise click.BadParameter(
                    f"Invalid hex value '{part}'. Use hex format (e.g., '9f', '1234')"
                )
        return result
    else:
        # No separators - parse as continuous hex string
        # Remove 0x prefix if present
        raw_str = data_str
        if data_str.lower().startswith('0x'):
            data_str = data_str[2:]

        # With a word size of 8, 16 or 32 bits, split into words of that
        # many hex digits
        if word_size in (8, 16, 32):
            # Check if the entire value exceeds the word size before splitting.
            # e.g., 0x1FF (511) should be rejected for 8-bit word size even though
            # it pads to "01FF" and splits into valid-looking bytes [0x01, 0xFF].
            try:
                full_value = _hex_int(data_str)
            except ValueError:
                raise click.BadParameter(
                    f"Invalid hex value '{raw_str}'. Use hex format (e.g., '9f', '01')"
                )
            if full_value > max_value and len(data_str) <= hex_digits_per_word + 1:
                # Single value that exceeds the word size
                raise click.BadParameter(
                    f"Hex value '0x{data_str}' exceeds {word_size}-bit range "
                    f"(max 0x{max_value:X})"
                )

            # Pad on the left to a whole number of words
            remainder = len(data_str) % hex_digits_per_word
            if remainder:
                data_str = '0' * (hex_digits_per_word - remainder) + data_str
            return [int(data_str[i:i + hex_digits_per_word], 16)
                    for i in range(0, len(data_str), hex_digits_per_word)]
        else:
            # Word size unknown: treat the whole string as one value
            try:
                value = _hex_int(data_str)
                if max_value is not None and value > max_value:
                    raise click.BadParameter(
                        f"Hex value '0x{data_str}' exceeds {word_size}-bit range "
                        f"(max 0x{max_value:X})"
                    )
                return [value]
            except ValueError:
                raise click.BadParameter(
                    f"Invalid hex value '{data_str}'. Use hex format"
                )


def _parse_fill_byte(fill_str: str) -> int:
    """
    Parse fill byte value: hex with a ``0x`` prefix, decimal otherwise.

    Supports:
    - "0xff" -> 255
    - "0xFF" -> 255
    - "255" -> 255
    - "10" -> 10 (decimal; write "0x10" for 16)
    """
    fill_str = fill_str.strip().lower()

    try:
        if fill_str.startswith('0x'):
            value = int(fill_str[2:], 16)
        elif fill_str.isdigit():
            value = int(fill_str, 10)
        else:
            raise ValueError(fill_str)
    except ValueError:
        raise click.BadParameter(
            f"Invalid fill value '{fill_str}'. Use hex with a 0x prefix (0xff) "
            f"or decimal (255)"
        )
    return value


def _saved_word_size(box_ip: str, netname: str) -> Optional[int]:
    """The word size saved on the net (``spi config --word-size``), for parsing.

    A run of hex like ``0x9f01020304`` is split into words of this size when
    ``--word-size`` is not given. A net with no saved word size uses the box's
    default of 8. Returns None when the net is not in the box's listing, which
    leaves parsing as it was (one word, validated by the box).
    """
    for net in _fetch_spi_nets(None, box_ip):
        if net.get("name") == netname:
            try:
                return int((net.get("params") or {}).get("word_size", 8))
            except (TypeError, ValueError):
                return None
    return None


def _read_data_file(filepath: str) -> List[int]:
    """
    Read binary data from file.

    Returns:
        List of byte values
    """
    try:
        with open(filepath, 'rb') as f:
            return list(f.read())
    except (IOError, OSError) as e:
        raise click.BadParameter(f"The CLI did not read the data file '{filepath}': {e}")


def _span_signals(pin_field: str, instrument: str) -> str:
    """Label a "FIO4-FIO7" style span with the signal each pin actually carries.

    The two LabJack families order their spans differently -- a U3 runs
    CS/CLK/MISO/MOSI while a T7 runs CS/CLK/MOSI/MISO -- so a span cannot be
    expanded positionally without knowing which part it belongs to. Returns ""
    when the field is not a span this function understands, leaving the caller
    to fall back to printing it raw.

    Mirrors _ud_spi_pin_config in box/lager/protocols/spi/dispatcher.py, whose
    docstring explains why the two orders must not be unified.
    """
    if not pin_field or "-" not in pin_field:
        return ""
    start, _, end = pin_field.partition("-")
    start_dio, end_dio = _lj_try_parse(start), _lj_try_parse(end)
    if start_dio is None or end_dio is None:
        return ""

    is_u3 = "u3" in (instrument or "").lower()
    width = end_dio - start_dio + 1
    if width == 4:
        order = ("CS", "CLK", "MISO", "MOSI") if is_u3 else ("CS", "CLK", "MOSI", "MISO")
    elif width == 3:
        # Three lines means CS is driven by hand; the rest keep their order.
        order = ("CLK", "MISO", "MOSI") if is_u3 else ("CLK", "MOSI", "MISO")
    else:
        return ""
    return " ".join(f"{sig}:{_lj_pin_name(start_dio + i)}"
                    for i, sig in enumerate(order))


def _lj_try_parse(name: str):
    """FIO4 / EIO0 / CIO1 / DIO7 / 7 -> DIO number, or None."""
    name = (name or "").strip().upper()
    for prefix, offset, count in (("FIO", 0, 8), ("EIO", 8, 8),
                                  ("CIO", 16, 4), ("MIO", 20, 3)):
        if name.startswith(prefix):
            try:
                idx = int(name[len(prefix):])
            except ValueError:
                return None
            return offset + idx if 0 <= idx < count else None
    if name.startswith("DIO"):
        name = name[3:]
    try:
        return int(name)
    except ValueError:
        return None


def _lj_pin_name(dio: int) -> str:
    for prefix, offset, count in (("FIO", 0, 8), ("EIO", 8, 8),
                                  ("CIO", 16, 4), ("MIO", 20, 3)):
        if offset <= dio < offset + count:
            return f"{prefix}{dio - offset}"
    return f"DIO{dio}"


def display_nets(ctx, box, netname: Optional[str] = None):
    """Display SPI nets with their configuration parameters."""
    spi_nets = _list_spi_nets(ctx, box)
    from ...core.net_helpers import emit_nets_json
    if emit_nets_json([r for r in spi_nets if netname is None or netname == r.get("name")]):
        return

    if not spi_nets:
        click.echo("No SPI nets found on this box.")
        click.echo("\nTo create an SPI net, add to saved_nets.json:")
        click.echo('  {')
        click.echo('    "name": "my_spi",')
        click.echo('    "role": "spi",')
        click.echo('    "instrument": "labjack_t7",')
        click.echo('    "params": {')
        click.echo('      "cs_pin": 0, "clk_pin": 1, "mosi_pin": 2, "miso_pin": 3')
        click.echo('    }')
        click.echo('  }')
        return

    table = Texttable()
    table.set_deco(Texttable.HEADER)
    table.set_max_width(0)  # Disable wrapping
    table.set_cols_dtype(["t", "t", "t", "t", "t", "t", "t"])
    table.set_cols_align(["l", "l", "l", "l", "l", "l", "l"])
    # The pin cell is self-labelled rather than relying on a fixed column
    # title: a U3's span is CS/CLK/MISO/MOSI and a T7's is CS/CLK/MOSI/MISO,
    # and one table can hold nets of both. A positional heading would have to
    # lie about one of them.
    table.header(["Name", "Instrument", "Pins", "Mode", "Frequency", "Word Size", "Bit Order"])

    for rec in spi_nets:
        if netname is None or netname == rec.get("name"):
            name = rec.get("name", "")
            instrument = rec.get("instrument", "labjack_t7")
            params = rec.get("params", {})

            # Pin configuration - check both params and pin field
            pin_field = rec.get("pin", "")
            if pin_field == "SPI0":
                # Aardvark - fixed hardware pins
                pins = "Fixed (MOSI/MISO/SCK/SS)"
            elif _span_signals(pin_field, instrument):
                pins = _span_signals(pin_field, instrument)
            elif params.get("cs_pin") is not None or params.get("clk_pin") is not None:
                # Params-based configuration (custom pins)
                def _dio_name(dio):
                    try:
                        n = int(dio)
                    except (TypeError, ValueError):
                        return str(dio)
                    for prefix, offset, count in (("FIO", 0, 8), ("EIO", 8, 8),
                                                  ("CIO", 16, 4), ("MIO", 20, 3)):
                        if offset <= n < offset + count:
                            return f"{prefix}{n - offset}"
                    return f"DIO{n}"

                cs = _dio_name(params["cs_pin"]) if params.get("cs_pin") is not None else "manual"
                clk = _dio_name(params.get("clk_pin", "?"))
                mosi = _dio_name(params.get("mosi_pin", "?"))
                miso = _dio_name(params.get("miso_pin", "?"))
                pins = f"CS:{cs} CLK:{clk} MISO:{miso} MOSI:{mosi}"
            else:
                pins = pin_field if pin_field else "?/?/?/?"

            # SPI parameters
            mode = params.get("mode", 0)
            # A net that never asked for a speed has none to show. The old
            # literal 1 MHz here was not merely a guess, it was wrong: the
            # dispatcher deliberately passes None for a U3 because 1 MHz is
            # far above the part's ceiling, so the table advertised a rate the
            # driver is specifically coded not to use.
            freq = params.get("frequency_hz")
            if freq is None:
                freq_str = "default"
            else:
                freq_str = (f"{freq/1_000_000:.1f}M" if freq >= 1_000_000
                            else f"{freq/1000:.0f}k")
            word_size = params.get("word_size", 8)
            bit_order = params.get("bit_order", "msb").upper()

            table.add_row([name, instrument, pins, str(mode), freq_str, str(word_size), bit_order])

    click.echo(table.draw())


def _format_spi_output(words: list, fmt: str, word_size: int) -> str:
    """Format SPI words for display (mirrors the box dispatcher's _format_output)."""
    if fmt == "json":
        return json.dumps({"data": words})
    if fmt == "bytes":
        return " ".join(str(w) for w in words)
    width = 2 if word_size == 8 else (4 if word_size == 16 else 8)
    return " ".join(f"{w:0{width}x}" for w in words)


def _run_spi_backend(ctx, box_ip, action: str, netname: str,
                     output_format: str = "hex", **params):
    """Drive SPI over the box's :9000 /net/command endpoint.

    The box returns the raw word list (plus the effective word size); the CLI
    formats it per --format / --word-size so behavior matches the old path.
    """
    result = post_net_command(ctx, box_ip, netname, action, role="spi",
                              quiet=True, **params)
    words = result.get("value") or []
    word_size = int(result.get("word_size", 8))
    from ...output import emit
    emit({"netname": netname, "action": action, "data": words, "word_size": word_size},
         lambda _: click.echo(_format_spi_output(words, output_format, word_size)))


# ---------- CLI ----------

@click.group(name="spi", cls=SPIGroup, invoke_without_command=True)
@click.argument("NETNAME", required=False, metavar="[NET_NAME]")
@click.pass_context
@click.option('--box', required=False, help="Lager Box name or IP")
def spi(ctx, netname, box):
    """Perform SPI data transfers"""
    # Store netname and box on context object (LagerContext)
    # Use provided netname, or fall back to default if not provided
    if netname is None:
        netname = get_default_net(ctx, 'spi')

    if netname is not None:
        ctx.obj.netname = netname

    # Store box param for subcommands
    ctx.obj.spi_box_param = box

    if ctx.invoked_subcommand is None:
        # Listing nets, or showing one net's saved config, only reads saved
        # nets: no auto-lock, and it proceeds under another holder's lock.
        # No subcommand - list nets or show net info
        target_box = resolve_box(ctx, box, read_only=True)

        if not netname:
            display_nets(ctx, target_box, None)
        else:
            # Show specific net configuration
            display_nets(ctx, target_box, netname)


spi.net_examples = [
    "lager spi spi1 transfer --data 0x9f 4 --box <BOX>",
    "lager spi spi1 read 4 --fill 0xFF --box <BOX>",
    "lager spi spi1 config --mode 0 --frequency 1M --box <BOX>",
    "lager spi spi1 --box <BOX>             (show net config)",
]


@spi.command()
@click.argument("NUM_WORDS", type=int)
@click.pass_context
@click.option('--box', required=False, help="Lager Box name or IP")
@click.option('--mode', type=click.Choice(["0", "1", "2", "3"]), default=None,
              help='SPI mode (0-3)')
@click.option('--bit-order', type=click.Choice(["msb", "lsb"]), default=None,
              help='Bit order')
@click.option('--frequency', default=None,
              help='Clock frequency (e.g., 1M, 500k, 1000000hz)')
@click.option('--cs-active', type=click.Choice(["low", "high"]), default=None,
              help='Chip select polarity')
@click.option('--keep-cs', is_flag=True, default=False,
              help='Keep CS asserted after transfer')
@click.option('--word-size', type=click.Choice(["8", "16", "32"]), default=None,
              help='Word size in bits')
@click.option('--data', 'data_str', default=None,
              help='Data to transmit (hex string, e.g., 0x9f01)')
@click.option('--data-file', type=click.Path(exists=True), default=None,
              help='File containing data to transmit')
@click.option('--fill', default="0xFF",
              help='Fill byte for padding: 0x-prefixed hex or decimal (default: 0xFF)')
@click.option('--format', 'output_format', type=click.Choice(["hex", "bytes", "json"]), default="hex",
              help='Output format')
def transfer(ctx, num_words, box, mode, bit_order, frequency, cs_active, keep_cs,
             word_size, data_str, data_file, fill, output_format):
    """
    Perform SPI transfer

    Sends data and receives response simultaneously (full-duplex).
    If data is shorter than NUM_WORDS, pads with --fill value.
    If data is longer than NUM_WORDS, truncates.

    Examples:

      \b
      # Read device ID (send 0x9f command, read 3 bytes)
      lager spi MY_SPI transfer --data 0x9f 4

      \b
      # Send data at 5MHz
      lager spi MY_SPI transfer --data "01 02 03 04" --frequency 5M 4

      \b
      # Output as JSON
      lager spi MY_SPI transfer --data 0x9f 4 --format json
    """
    # Use box from subcommand option, fall back to group-level option
    box_param = box if box is not None else getattr(ctx.obj, 'spi_box_param', None)
    box_ip, _ = _resolve_box_with_name(ctx, box_param)

    netname = getattr(ctx.obj, 'netname', None)
    if not netname:
        net_not_specified_error('SPI', 'spi').die()

    if data_str and data_file:
        raise click.UsageError("Give --data or --data-file, not both.")

    # Word size for parsing: --word-size, else the net's saved word size.
    ws = int(word_size) if word_size else None
    parse_ws = ws if ws is not None else (
        _saved_word_size(box_ip, netname) if data_str else None)

    # Parse data with appropriate word size
    data = []
    if data_str:
        data = _parse_hex_data(data_str, word_size=parse_ws)
    elif data_file:
        data = _read_data_file(data_file)

    # Parse fill value
    fill_value = _parse_fill_byte(fill)

    # Build overrides
    overrides = {}
    if mode is not None:
        overrides['mode'] = int(mode)
    if bit_order is not None:
        overrides['bit_order'] = bit_order
    if frequency is not None:
        overrides['frequency_hz'] = _parse_frequency(frequency)
    if cs_active is not None:
        overrides['cs_active'] = cs_active
    if word_size is not None:
        overrides['word_size'] = ws

    _run_spi_backend(
        ctx, box_ip, "transfer",
        netname=netname,
        n_words=num_words,
        data=data,
        fill=fill_value,
        keep_cs=keep_cs,
        output_format=output_format,
        overrides=overrides if overrides else None,
    )


@spi.command()
@click.argument("NUM_WORDS", type=int)
@click.pass_context
@click.option('--box', required=False, help="Lager Box name or IP")
@click.option('--mode', type=click.Choice(["0", "1", "2", "3"]), default=None,
              help='SPI mode (0-3)')
@click.option('--bit-order', type=click.Choice(["msb", "lsb"]), default=None,
              help='Bit order')
@click.option('--frequency', default=None,
              help='Clock frequency (e.g., 1M, 500k)')
@click.option('--cs-active', type=click.Choice(["low", "high"]), default=None,
              help='Chip select polarity')
@click.option('--keep-cs', is_flag=True, default=False,
              help='Keep CS asserted after transfer')
@click.option('--word-size', type=click.Choice(["8", "16", "32"]), default=None,
              help='Word size in bits')
@click.option('--fill', default="0xFF",
              help='Fill byte to send while reading: 0x-prefixed hex or decimal (default: 0xFF)')
@click.option('--format', 'output_format', type=click.Choice(["hex", "bytes", "json"]), default="hex",
              help='Output format')
def read(ctx, num_words, box, mode, bit_order, frequency, cs_active, keep_cs,
         word_size, fill, output_format):
    """
    Read data from SPI slave

    Sends fill bytes while reading response.

    Example:
      lager spi MY_SPI read 5 --fill 0xFF
    """
    box_param = box if box is not None else getattr(ctx.obj, 'spi_box_param', None)
    box_ip, _ = _resolve_box_with_name(ctx, box_param)

    netname = getattr(ctx.obj, 'netname', None)
    if not netname:
        net_not_specified_error('SPI', 'spi').die()

    fill_value = _parse_fill_byte(fill)

    overrides = {}
    if mode is not None:
        overrides['mode'] = int(mode)
    if bit_order is not None:
        overrides['bit_order'] = bit_order
    if frequency is not None:
        overrides['frequency_hz'] = _parse_frequency(frequency)
    if cs_active is not None:
        overrides['cs_active'] = cs_active
    if word_size is not None:
        overrides['word_size'] = int(word_size)

    _run_spi_backend(
        ctx, box_ip, "read",
        netname=netname,
        n_words=num_words,
        fill=fill_value,
        keep_cs=keep_cs,
        output_format=output_format,
        overrides=overrides if overrides else None,
    )


@spi.command()
@click.pass_context
@click.option('--box', required=False, help="Lager Box name or IP")
@click.option('--mode', type=click.Choice(["0", "1", "2", "3"]), default=None,
              help='SPI mode (0-3)')
@click.option('--bit-order', type=click.Choice(["msb", "lsb"]), default=None,
              help='Bit order')
@click.option('--frequency', default=None,
              help='Clock frequency (e.g., 1M, 500k)')
@click.option('--cs-active', type=click.Choice(["low", "high"]), default=None,
              help='Chip select polarity')
@click.option('--word-size', type=click.Choice(["8", "16", "32"]), default=None,
              help='Word size in bits')
@click.option('--cs-mode', type=click.Choice(["auto", "manual"]), default=None,
              help='CS assertion mode: auto (hardware SS) or manual (user-managed GPIO)')
def config(ctx, box, mode, bit_order, frequency, cs_active, word_size, cs_mode):
    """
    Configure SPI parameters

    Sets the SPI configuration for subsequent transfers.

    Example:

      \b
      lager spi MY_SPI config --mode 0 --frequency 5M --word-size 8

      \b
      # Use manual CS mode for Aardvark (manage CS via separate GPIO net)
      lager spi MY_SPI config --cs-mode manual
    """
    box_param = box if box is not None else getattr(ctx.obj, 'spi_box_param', None)
    box_ip, _ = _resolve_box_with_name(ctx, box_param)

    netname = getattr(ctx.obj, 'netname', None)
    if not netname:
        net_not_specified_error('SPI', 'spi').die()

    params = {}
    if mode is not None:
        params["mode"] = int(mode)
    if bit_order is not None:
        params["bit_order"] = bit_order
    if frequency is not None:
        params["frequency_hz"] = _parse_frequency(frequency)
    if word_size is not None:
        params["word_size"] = int(word_size)
    if cs_active is not None:
        params["cs_active"] = cs_active
    if cs_mode is not None:
        params["cs_mode"] = cs_mode

    post_net_command(ctx, box_ip, netname, "config", role="spi", **params)


@spi.command()
@click.argument("DATA", required=True)
@click.pass_context
@click.option('--box', required=False, help="Lager Box name or IP")
@click.option('--mode', type=click.Choice(["0", "1", "2", "3"]), default=None,
              help='SPI mode (0-3)')
@click.option('--bit-order', type=click.Choice(["msb", "lsb"]), default=None,
              help='Bit order')
@click.option('--frequency', default=None,
              help='Clock frequency (e.g., 1M, 500k)')
@click.option('--cs-active', type=click.Choice(["low", "high"]), default=None,
              help='Chip select polarity')
@click.option('--keep-cs', is_flag=True, default=False,
              help='Keep CS asserted after transfer')
@click.option('--word-size', type=click.Choice(["8", "16", "32"]), default=None,
              help='Word size in bits')
@click.option('--format', 'output_format', type=click.Choice(["hex", "bytes", "json"]), default="hex",
              help='Output format')
def write(ctx, data, box, mode, bit_order, frequency, cs_active, keep_cs,
          word_size, output_format):
    """
    Write data to SPI slave

    Performs a full-duplex transfer but outputs the received data.

    A run of hex with no separators is split into words of --word-size,
    or of the net's saved word size (8 unless `spi config` changed it).

    Example:
      lager spi MY_SPI write 0x9f01020304
    """
    box_param = box if box is not None else getattr(ctx.obj, 'spi_box_param', None)
    box_ip, _ = _resolve_box_with_name(ctx, box_param)

    netname = getattr(ctx.obj, 'netname', None)
    if not netname:
        net_not_specified_error('SPI', 'spi').die()

    # Word size for parsing: --word-size, else the net's saved word size.
    # Only parsing uses the saved size; it is not sent as an override.
    ws = int(word_size) if word_size else None
    parse_ws = ws if ws is not None else _saved_word_size(box_ip, netname)

    data_bytes = _parse_hex_data(data, word_size=parse_ws)

    overrides = {}
    if mode is not None:
        overrides['mode'] = int(mode)
    if bit_order is not None:
        overrides['bit_order'] = bit_order
    if frequency is not None:
        overrides['frequency_hz'] = _parse_frequency(frequency)
    if cs_active is not None:
        overrides['cs_active'] = cs_active
    if word_size is not None:
        overrides['word_size'] = ws

    _run_spi_backend(
        ctx, box_ip, "read_write",
        netname=netname,
        data=data_bytes,
        keep_cs=keep_cs,
        output_format=output_format,
        overrides=overrides if overrides else None,
    )
