# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.agent.safety

    What each `lager` command does to the bench, for AI agents and scripts.

    Every visible command is in exactly one class:

    * ``read``        -- reads the box, the bench or local config, and changes
                         nothing. An agent may run it without asking.
    * ``actuate``     -- changes the state of an instrument or the DUT: power,
                         flash, bus writes, motion, USB power. An agent asks a
                         human first.
    * ``admin``       -- changes the box, its software, its saved nets, the
                         local configuration or credentials. An agent asks a
                         human first.
    * ``interactive`` -- needs a human at a terminal (a TUI, a shell, an
                         editor). An agent does not run it.

    The table is the source for the skill's safety section, the generated
    command reference (``tools/gen_agent_commands.py``, which fails when a
    command is missing here, so a new command cannot ship unclassified), and
    ``LAGER_READ_ONLY`` (:mod:`cli.agent.read_only`), which runs only ``read``.
"""

READ = 'read'
ACTUATE = 'actuate'
ADMIN = 'admin'
INTERACTIVE = 'interactive'
CLASSES = (READ, ACTUATE, ADMIN, INTERACTIVE)


def _paths(text):
    """One command path per non-blank line; ``#`` starts a comment."""
    out = []
    for line in text.splitlines():
        line = line.split('#', 1)[0].strip()
        if line:
            out.append(line)
    return out


_READ = _paths('''
    adc
    agent guide
    agent status
    arm
    arm get-acceleration
    arm position
    audio
    audio detect
    audio level
    audio noise-floor
    audio record
    audio wait-for-silence
    audio wait-for-sound
    battery
    battery model-export
    battery models
    battery state
    binaries
    binaries list
    ble info
    ble scan
    ble-sniffer
    ble-sniffer capture
    ble-sniffer rssi
    ble-sniffer scan
    ble-sniffer status
    blufi scan
    blufi status
    blufi version
    blufi wifi-scan
    box-config
    box-config apt list
    box-config audit
    box-config cargo list
    box-config diff
    box-config env list
    box-config export
    box-config mcp-token status
    box-config mount list
    box-config network-mode show
    box-config npm list
    box-config pip list
    box-config show
    box-config status
    box-config sysctl list
    box-config udev list
    box-config validate
    box-config volume list
    boxes
    boxes export
    boxes list
    console                 # --send writes to the device: see NOTES
    debug
    debug health
    debug status
    defaults
    defaults list
    devenv commands
    devenv env list
    devenv mount list
    devenv show
    diagnose
    dmm
    drivers
    drivers list
    drivers show
    eload
    eload state
    energy
    energy read
    energy stats
    gpi
    hello
    hsm
    hsm info
    hsm objects
    hsm pubkey
    i2c
    i2c read
    i2c scan
    id
    id check
    id export
    id new
    instruments
    logic
    logic measure dc-neg
    logic measure dc-pos
    logic measure freq
    logic measure period
    logic measure pw-neg
    logic measure pw-pos
    logs docker
    logs size
    nets
    nets diff
    nets export
    nets show
    nets show-script
    nets state
    policy show
    policy validate
    router dhcp-leases
    router interfaces
    router system-info
    router wireless-clients
    router wireless-interfaces
    runs
    runs download
    runs list
    runs show
    scope
    scope cursor
    scope display
    scope measure duty-cycle-neg
    scope measure duty-cycle-pos
    scope measure freq
    scope measure period
    scope measure pulse-width-neg
    scope measure pulse-width-pos
    scope measure vavg
    scope measure vmax
    scope measure vmin
    scope measure vpp
    scope measure vrms
    scope status
    scope stream capture
    scope stream status
    scope trigger
    solar
    spi
    spi read
    supply
    supply state
    thermocouple
    uart                    # --send writes to the device: see NOTES
    usb
    usb state
    watt
    watt all
    watt current
    watt power
    watt voltage
    webcam
    webcam record
    webcam snapshot
    webcam status
    webcam url
    whoami
''')

_ACTUATE = _paths('''
    arm disable-motor
    arm enable-motor
    arm go-home
    arm move
    arm move-by
    arm read-and-save-position
    arm set-acceleration
    battery batt-empty
    battery batt-full
    battery capacity
    battery clear
    battery clear-ocp
    battery clear-ovp
    battery current-limit
    battery disable
    battery enable
    battery mode
    battery model
    battery ocp
    battery ovp
    battery set
    battery soc
    battery voc
    bench safe
    ble connect
    ble disconnect
    ble-sniffer stop
    blufi connect
    blufi provision
    custom
    dac
    debug disconnect
    debug erase
    debug flash
    debug gdbserver
    debug memrd             # can halt or reset the target: see NOTES
    debug reset
    eload cc
    eload cp
    eload cr
    eload cv
    eload disable
    eload enable
    eload range
    eload von
    exec
    gpo
    id set
    hsm blink
    hsm sign
    i2c config
    i2c transfer
    i2c write
    lease
    logic cursor hide
    logic cursor move-a
    logic cursor move-b
    logic cursor set-a
    logic cursor set-b
    logic disable
    logic enable
    logic start
    logic start-single
    logic stop
    logic trigger edge
    logic trigger i2c
    logic trigger pulse
    logic trigger spi
    logic trigger uart
    nets apply-power-up
    python
    router block-internet
    router connect
    router disable-interface
    router enable-interface
    router reboot
    router run
    scope acquire
    scope autoscale
    scope coupling
    scope cursor hide
    scope cursor move-a
    scope cursor move-b
    scope cursor off
    scope cursor set-a
    scope cursor set-b
    scope cursor time
    scope cursor volts
    scope disable
    scope display fft
    scope display math
    scope display persistence
    scope display xy
    scope display zoom
    scope enable
    scope fft
    scope force
    scope probe
    scope roll
    scope scale
    scope start
    scope stop
    scope stream config
    scope stream start
    scope stream stop
    scope timebase
    scope trigger edge
    scope trigger holdoff
    scope trigger i2c
    scope trigger pulse
    scope trigger spi
    scope trigger uart
    solar irradiance
    solar mpp-current
    solar mpp-voltage
    solar resistance
    solar set
    solar stop
    solar temperature
    solar voc
    spi config
    spi transfer
    spi write
    supply clear-ocp
    supply clear-ovp
    supply current
    supply disable
    supply enable
    supply set
    supply voltage
    usb cycle
    usb disable
    usb enable
    usb recover
    usb toggle
    webcam start
    webcam start-all
    webcam stop
    webcam stop-all
    webcam view
''')

_ADMIN = _paths('''
    agent install
    agent uninstall
    battery model-create
    binaries add
    binaries remove
    box-config apply
    box-config apt add
    box-config apt remove
    box-config cargo add
    box-config cargo remove
    box-config copy
    box-config edit
    box-config env set
    box-config env unset
    box-config import
    box-config init
    box-config mcp-token disable
    box-config mcp-token enable
    box-config mcp-token rotate
    box-config mount add
    box-config mount remove
    box-config network-mode set
    box-config network-mode unset
    box-config npm add
    box-config npm remove
    box-config pip add
    box-config pip import-legacy
    box-config pip remove
    box-config repair
    box-config reset
    box-config restart
    box-config sysctl set
    box-config sysctl unset
    box-config udev add
    box-config udev remove
    box-config volume add
    box-config volume remove
    boxes add
    boxes add-all
    boxes delete
    boxes delete-all
    boxes edit
    boxes import
    boxes lock
    boxes unlock
    defaults add
    defaults delete adc-net
    defaults delete arm-net
    defaults delete audio-net
    defaults delete battery-net
    defaults delete ble-sniffer-net
    defaults delete box
    defaults delete dac-net
    defaults delete debug-net
    defaults delete dmm-net
    defaults delete eload-net
    defaults delete energy-net
    defaults delete gpio-net
    defaults delete i2c-net
    defaults delete logic-net
    defaults delete scope-net
    defaults delete serial-port
    defaults delete solar-net
    defaults delete spi-net
    defaults delete supply-net
    defaults delete thermocouple-net
    defaults delete uart-net
    defaults delete usb-net
    defaults delete user
    defaults delete watt-meter-net
    defaults delete webcam-net
    defaults delete-all
    devenv add
    devenv create
    devenv delete
    devenv env set
    devenv env unset
    devenv mount add
    devenv mount remove
    devenv set
    devenv unset
    drivers install
    drivers reinstall-deps
    drivers remove
    hsm delete
    hsm generate
    hsm reset
    install
    install-wheel
    login
    logout
    logs clean
    nets add
    nets add-all
    nets add-batch
    id add
    nets add-custom
    nets apply
    nets assign
    nets delete
    nets delete-all
    nets remove-script
    nets rename
    nets set-capture
    nets set-console
    nets set-power-up
    nets set-safe-state
    nets set-script
    policy clear
    policy init
    policy set
    router add-net
    router reset
    ssh-setup
    uninstall
    update
''')

_INTERACTIVE = _paths('''
    battery tui
    devenv terminal
    nets tui
    scope stream web
    ssh
    supply tui
    terminal
''')


def _build():
    table = {}
    for cls, paths in ((READ, _READ), (ACTUATE, _ACTUATE),
                       (ADMIN, _ADMIN), (INTERACTIVE, _INTERACTIVE)):
        for path in paths:
            if path in table:
                raise ValueError(f'{path!r} is classified twice')
            table[path] = cls
    return table


#: Command path (``'supply voltage'``) -> safety class.
SAFETY = _build()

#: Commands whose class depends on their arguments.
NOTES = {
    'console': 'reads the box capture of a uart net, or of RTT channel N as DEBUGNET:rttN, and never takes the port from other readers; `--send` writes to the device (actuate). With no NET_NAME it lists the running captures',
    'uart': 'reads; `--send` writes to the device (actuate). A read holds the port for itself while it runs: another `uart` on that net, or a script that opens it, fails until it ends, and `--force` takes it over from the other session. Keep reads bounded. With no NET_NAME it lists the uart nets and scans the box USB devices, as `instruments` does. If `nets` shows no uart net, stop: do not run it to probe',
    'debug memrd': 'not a passive read: `--halt`, or a DA1469x QSPI address without `--no-halt`, halts the target, and on any DA1469x the box first resets and halts it, which reboots the DUT, unless `--no-reset`',
    'instruments': 'the USB scan can send a handshake to serial ports to find a robot arm; run it only when `nets` does not answer the question',
    'id export': 'writes the bench and DUT folders, at the revisions lager.yaml pins, into a local folder (a new temporary one by default); the working copy is not touched',
    'id set': 'writes the bench and DUT UIDs into the ID net (an EEPROM or USB stick when the net uses one); under a bench policy it needs the flash permission on the ID net',
    'nets apply': 'when the bench file links uart nets to USB hub ports and the box has two or more adapters of one model, it turns those hub ports off and on to tell the adapters apart, which cuts power to anything else on them; it asks first unless `--yes`',
    'nets diff': 'runs the same USB scan as `instruments`, which can send a handshake to serial ports',
    'nets export': 'runs the same USB scan as `instruments`, which can send a handshake to serial ports; `--output` writes a file and a scripts/ folder on this machine',
    'scope start': '`--single` leaves the trigger in single mode after the capture',
    'gpi': 'on a LabJack, sets the pin to an input, which stops a level `gpo` drives on it',
    'scope stream capture': 'needs a running stream: `scope stream start` is actuate, ask first. `--output` is a path on the box',
    'usb cycle': "cuts power to the port, which can power the DUT or the box's own instruments: ask even when the human asked for it, and say what the port powers",
    'usb disable': "cuts power to the port, which can power the DUT or the box's own instruments: ask even when the human asked for it, and say what the port powers",
    'debug gdbserver': '`--rtt` alone only reads, but starting the server can halt or reset the target',
    'supply voltage': 'reads with no value',
    'supply current': 'reads with no value',
    'dac': 'reads with no value',
    'eload cc': 'reads with no value',
    'eload cv': 'reads with no value',
    'eload cr': 'reads with no value',
    'eload cp': 'reads with no value',
    'eload range': 'reads with no value. A change brings back the CC setpoint that range last had',
    'eload von': 'reads with no value and no latch option',
    'scope acquire': 'reads with no mode',
    'scope roll': 'reads with no mode',
    'scope trigger holdoff': 'reads with no value',
    'battery mode': 'reads with no value',
    'battery soc': 'reads with no value',
    'battery voc': 'reads with no value',
    'battery capacity': 'reads with no value',
    'battery current-limit': 'reads with no value',
    'battery ocp': 'reads with no value',
    'battery ovp': 'reads with no value',
    'battery batt-full': 'reads with no value',
    'battery batt-empty': 'reads with no value',
    'solar irradiance': 'even a read turns the simulator on (PV mode)',
    'solar temperature': 'even a read turns the simulator on (PV mode)',
    'solar resistance': 'even a read turns the simulator on (PV mode)',
    'boxes lock': 'changes who may use a shared box',
    'webcam view': 'reads with no options. A change moves the picture for everyone who watches the stream; `webcam snapshot --region` looks closer and changes nothing',
    'webcam snapshot': '`--full-res` stops the stream for 2 to 4 seconds while the camera takes the still',
    'webcam record': 'returns after `--duration` seconds. A stream makes one recording at a time',
    'python': 'runs a script on the box; the script decides what it touches',
    'exec': 'runs a command in the dev environment',
    'lease': 'runs a command against a leased box',
}


#: Commands classed ``actuate`` that only read when every one of these
#: parameters is left out (``lager supply NET voltage`` reads the voltage).
READS_WITHOUT = {
    'supply voltage': ('value', 'ocp', 'ovp'),
    'supply current': ('value', 'ocp', 'ovp'),
    # No voltage: the box reads the DAC back.
    'dac': ('voltage',),
    # No value: the box queries the setting (:BATT:SIM:...?) and writes nothing.
    'battery batt-empty': ('value',),
    'battery batt-full': ('value',),
    'battery capacity': ('value',),
    'battery current-limit': ('value',),
    'battery ocp': ('value',),
    'battery ovp': ('value',),
    'battery soc': ('value',),
    'battery voc': ('value',),
    'battery mode': ('mode_type',),
    'battery model': ('partnumber',),
    # No value: read_setpoint queries that mode's level; the mode is not switched.
    'eload cc': ('value',),
    'eload cv': ('value',),
    'eload cr': ('value',),
    'eload cp': ('value',),
    # No value: the box queries :CRANge? and the CC setpoint.
    'eload range': ('value',),
    'eload von': ('value', 'latch'),
    # No mode / seconds: the scope daemon's Get* query.
    'scope acquire': ('mode', 'count'),
    'scope roll': ('mode',),
    'scope trigger holdoff': ('seconds',),
    # No option: the box reads the stream's zoom, pan and orientation.
    'webcam view': ('zoom', 'zoom_by', 'center', 'pan', 'region', 'rotate',
                    'flip_h', 'flip_v', 'reset'),
    # Not here on purpose: `solar irradiance` / `resistance` with no value. The
    # box's solar adapter calls enable() (PV mode on) before every read.
}

#: Commands classed ``read`` that change something when any of these
#: parameters is given (``lager uart NET --send TEXT`` writes to the device).
ACTUATES_WITH = {
    'uart': ('send', 'interactive', 'force'),
    'console': ('send',),
}


def classify(path):
    """The safety class of a command path, or ``None`` if unclassified."""
    return SAFETY.get(path)


def _given(value):
    return value is not None and value is not False and value != ()


def classify_call(path, params):
    """The safety class of one call: a command path and its parsed parameters.

    Same as :func:`classify`, except for the commands in ``READS_WITHOUT`` and
    ``ACTUATES_WITH``, whose class depends on what was passed.
    """
    cls = classify(path)
    if cls == ACTUATE and path in READS_WITHOUT:
        if not any(_given(params.get(name)) for name in READS_WITHOUT[path]):
            return READ
    if cls == READ and path in ACTUATES_WITH:
        if any(_given(params.get(name)) for name in ACTUATES_WITH[path]):
            return ACTUATE
    return cls


#: The line ``--help`` adds for each class: what the class means for an agent.
HELP_LINES = {
    READ: 'Safety: read. An agent may run it without asking.',
    ACTUATE: ('Safety: actuate. It can change an instrument or the DUT; an '
              'agent asks the human first, unless the human asked for this '
              'exact action.'),
    ADMIN: ('Safety: admin. It changes the box or the configuration; an agent '
            'asks the human first.'),
    INTERACTIVE: ('Safety: interactive. It needs a human at a terminal; an '
                  'agent does not run it.'),
}


def help_line(path):
    """The safety line ``--help`` shows for a command path, or ``None``."""
    cls = classify(path)
    if cls not in HELP_LINES:
        return None
    line = HELP_LINES[cls]
    if path in NOTES:
        line += f' Note: {NOTES[path]}.'
    return line


class safety_in_help:
    """While active, end each command's ``--help`` with its safety class.

    An agent reads ``--help`` before it runs a command it does not know, so
    the class (and what it means: ask first) is where the agent looks, not
    only in the skill it may not have loaded. Wraps
    :meth:`click.Command.format_help`, after the examples some command
    classes add; unclassified commands are unchanged.
    """

    def __enter__(self):
        import click
        from .read_only import command_path
        self._saved = click.Command.format_help
        real = self._saved

        def format_help(command, ctx, formatter):
            real(command, ctx, formatter)
            line = help_line(command_path(ctx))
            if line:
                formatter.write_paragraph()
                formatter.write_text(line)

        click.Command.format_help = format_help
        return self

    def __exit__(self, *exc):
        import click
        click.Command.format_help = self._saved
        return False
