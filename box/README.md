# Lager Box

Software that runs on Lager box hardware -- dedicated Linux devices that bridge CLI commands to physical test equipment, embedded targets, and lab instruments.

## Directory Layout

```
box/
  lager/                  # Python application (runs inside Docker)
    automation/           # USB hub, robotic arm, webcam, audio drivers
    binaries/             # Firmware binary management
    blufi/                # ESP32 WiFi provisioning via BLE
    debug/                # Embedded debug interfaces (J-Link, OpenOCD)
    dispatchers/          # Command routing (BaseDispatcher pattern)
    docker/               # Dockerfile and container support files
    exec/                 # Remote command execution
    http_handlers/        # Flask HTTP + WebSocket route handlers
    instrument_wrappers/  # Low-level instrument drivers (Keithley, Keysight, Rigol, EA)
    io/                   # ADC, DAC, GPIO (LabJack T7)
    mcp/                  # MCP server for AI agent integration (port 8100)
    measurement/          # Oscilloscope, DMM, thermocouple, watt meter
    nets/                 # Net/device/mux framework (hardware abstraction)
    power/                # Power supply, battery emulator, solar sim, eload
    protocols/            # UART, BLE, BLE sniffer, WiFi, I2C, SPI
    python/               # User script executor (lager python)
    scripts/              # Utility scripts
    testing/              # On-box test helpers
  oscilloscope-daemon/    # Rust scope daemon (PicoScope, Rigol MSO5000/DS1000Z)
  third_party/            # Third-party tool integration
  udev_rules/             # udev rules for USB device permissions
  start_box.sh            # Host-side script that launches the Docker container
```

## Building

The box application runs inside a Docker container. To build:

```bash
cd lager
docker build -f docker/box.Dockerfile -t lager-box .
```

The Dockerfile downloads proprietary SDKs (LabJack LJM, Acroname BrainStem) at build time from their official sources.

## Deployment

Boxes are deployed via `lager update` from the CLI. The flow is:

1. Push code to the repository
2. Run `lager update --box <name> --version <branch>` from the CLI
3. The box pulls the update, rebuilds the container, and restarts

`start_box.sh` on the host launches the Docker container with the appropriate device mounts, network configuration, and environment variables.

## Architecture

Each box runs multiple services inside a single Docker container:

| Service | Port | Purpose |
|---------|------|---------|
| Python Execution | 5000 | User script execution (`lager python`) |
| Hardware Invocation | 8080 | Device method proxy |
| **MCP Server** | **8100** | **AI agent integration (any MCP-compatible client)** |
| Debug Service | 8765 | Embedded debugging (GDB, J-Link) |
| HTTP+WebSocket | 9000 | CLI hardware control (UART, supply, etc.) |

These are the ports the container listens on. `start_box.sh` publishes them on the host by
default; under `--no-publish` none of them are published and the container is reachable only
on the `lagernet` Docker network, so `<box-ip>:<port>` will not connect on such a box.

With no flag and no `/etc/lager/no_publish` marker, `start_box.sh` checks whether another
container on `lagernet` already publishes ports 5000, 8080, 8765 or 9000. Such a container is a
gateway in front of lager, so the start switches to `--no-publish` and writes the marker. If any
other container holds a port that lager would publish, `start_box.sh` exits with status 5 and
names the port and the container. It checks before it stops the running lager container.
`start_box.sh --preflight` runs only these checks, and `lager install` and `lager update` run
it before they stop anything.

Set `LAGER_MCP_NO_PUBLISH=1` with `lager box-config env set` to leave port 8100 unpublished.
The other ports stay published, and the MCP server still runs inside the container.

By default the MCP server asks for no credential. `lager box-config mcp-token enable` makes it
require a bearer token (`mcp/auth.py`). The token is the file `/etc/lager/mcp_token`, and its
existence is the switch. A token file that the server cannot read closes the port. It does not
open it.

The **MCP server** (`mcp/server.py`) describes the bench and the DUT to AI coding agents via the Model Context Protocol: nets, instruments, DUT context, capabilities and the API reference. It is read-only by default; the agent runs its test over the CLI (`lager python`). The same description is served whole as the **bench manifest** at `GET /bench` on the :9000 server (`http_handlers/bench_manifest_handler.py`), built from `mcp/engine/manifest.py`, for a client that keeps a copy of many boxes. See the [main README](../README.md#mcp-server-ai-agent-integration) for agent setup instructions.

Hardware is accessed through **nets** — named references to physical connections defined in the box configuration. The dispatcher pattern routes commands to the correct driver based on the net's device type.

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for details.
