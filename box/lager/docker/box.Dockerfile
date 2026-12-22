# syntax=docker/dockerfile:1.4
# The base image is pinned by digest, not only by tag. Docker Hub rebuilds this
# tag regularly, and a moved base gives every layer above it a new digest -- a
# full ~1 GB download for every box, from a release that may have changed
# nothing. Dependabot moves the pin as a reviewable PR (.github/dependabot.yml).
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app/lager

# flex/bison are not here: they moved to the uldaq stage below, the only
# place that needs them (autoreconf). ccache/ninja-build are dropped
# outright -- nothing in this repo invokes either and no build here was
# wired to use them, so they were pure image weight; a container script
# that wants them has to install them itself. Node comes from the official
# tarball below rather than Debian's `nodejs npm` meta-packages, which pull
# ~400 unused `node-*` packages and dominate cold-build time.
#
# libclang-dev is here for bindgen: `lager update` builds the oscilloscope
# daemon in a throwaway container from this image, and the daemon's build.rs
# generates the PicoScope FFI bindings, which loads libclang at build time.
# Without it the build has to `apt-get install libclang-dev` first -- which
# is how it was done by hand, and it vanished with the container's writable
# layer the first time the container was recreated.
RUN apt-get update && apt-get install -y ca-certificates libusb-1.0-0-dev libudev-dev \
	libhidapi-dev git gcc python-dev-is-python3 python3-pip python3-venv xz-utils build-essential bluetooth ssh openssh-client \
	cups-client lpr zlib1g-dev wget libjpeg-dev libpng-dev libfreetype6-dev \
	fswebcam automake g++ libtool libleptonica-dev make pkg-config libpango1.0-dev gdb-multiarch tesseract-ocr libtesseract-dev \
	libturbojpeg0-dev v4l-utils \
	alsa-utils \
	libclang-dev \
	wireless-tools \
	tini \
	gnupg \
	openocd \
	&& wget -qO /usr/share/keyrings/phidgets.gpg https://www.phidgets.com/gpgkey/pubring.gpg \
	&& echo deb [signed-by=/usr/share/keyrings/phidgets.gpg] http://www.phidgets.com/debian bookworm main > /etc/apt/sources.list.d/phidgets.list \
	&& apt-get update \
	&& apt-get install -y libphidget22 \
	&& rm -rf /var/lib/apt/lists/* \
    && update-alternatives --install /usr/bin/python python /usr/bin/python3 10 \
    && python -m pip install --upgrade \
      pip \
      virtualenv \
    && :

# Node.js + npm from the official binary tarball (~50MB) instead of apt's
# `nodejs` meta-package (~500MB of unused node-* tooling). Needed at runtime
# so start_box.sh can `npm install -g` box_config.npm_packages. Multi-arch:
# dpkg arch → node dist arch.
# Pin + verify: Debian-signed apt packages are replaced by an upstream tarball,
# so HTTPS alone is not enough — check SHASUMS256.txt before extracting.
# Node compiles its CA roots into the binary, so a trust-store fix reaches the
# box only through this pin. 22.23.4 rejects the compromised eMudhra
# intermediates; 24.x has no armv7l tarball, so armhf boxes stay on 22 LTS.
ENV NODE_VERSION=22.23.4
RUN arch="$(dpkg --print-architecture)" \
	&& case "$arch" in \
		amd64) node_arch=x64 ;; \
		arm64) node_arch=arm64 ;; \
		armhf) node_arch=armv7l ;; \
		*) echo "unsupported arch for Node.js: $arch" >&2; exit 1 ;; \
	esac \
	&& cd /tmp \
	&& tarball="node-v${NODE_VERSION}-linux-${node_arch}.tar.xz" \
	&& wget -q "https://nodejs.org/dist/v${NODE_VERSION}/${tarball}" \
	&& wget -q "https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt" \
	&& grep " ${tarball}$" SHASUMS256.txt | sha256sum -c - \
	&& tar -xJf "${tarball}" --strip-components=1 -C /usr/local \
	&& rm -f "${tarball}" SHASUMS256.txt \
	&& node --version && npm --version

# PicoScope SDK is mounted from host at runtime via start_box.sh
# The SDK library is at /opt/picoscope/lib/libps2000.so on the host
# This avoids the systemd reload error that occurs when installing in Docker

# LabJack LJM SDK, downloaded at build time. MIT; the library bundles Boost
# (BSL-1.0) and gRPC (Apache-2.0), and the installer's license.txt carries all
# three. The image ships that file, so `install` fails the build if a new
# installer stops providing it.
# See: https://support.labjack.com/docs/ljm-software-installer-downloads-t4-t7-t8-digit
# Docker install pattern from: https://github.com/labjack/ljm_docker
RUN apt-get update && apt-get install -y unzip && rm -rf /var/lib/apt/lists/* \
	&& wget -q https://files.labjack.com/installers/LJM/Linux/x64/release/LabJack-LJM_2024-06-10.zip \
	&& unzip LabJack-LJM_2024-06-10.zip \
	&& ./labjack_ljm_installer.run -- --without-kipling --no-restart-device-rules \
	&& ldconfig \
	&& rm -f LabJack-LJM_2024-06-10.zip labjack_ljm_installer.run \
	&& test -f /usr/local/lib/libLabJackM.so \
	&& install -D -m 0644 /usr/local/share/LabJack/license.txt /usr/share/licenses/lager/vendor/labjack-ljm.txt

# LabJack Exodriver (liblabjackusb) -- the U3/U6/UE9 low-level driver.
# Separate from LJM above and not a substitute for it: LJM drives the T-series
# and does not talk to the U3 at all, while the Exodriver drives the U3 and does
# not talk to the T7. A box with both LabJack families needs both libraries.
# libusb-1.0-0-dev is already installed by the base apt layer at the top.
#
# Builds liblabjackusb directly rather than running the repo's install.sh:
# that script also installs 90-labjack.rules and prods udev, which is both
# pointless in a container (udev runs on the host -- see
# box/udev_rules/99-instrument.rules) and a way for the build to fail.
# The assertion is a glob because the Makefile installs a versioned
# liblabjackusb.so.<major>.<minor>.<patch> plus symlinks, not a bare .so.
#
# Pinned to a tag, like the LJM installer above pins a dated artifact. An
# unpinned clone takes whatever the default branch holds at build time, so two
# boxes built a week apart get different driver code with no record of it --
# and upstream's default branch is currently ahead of its newest tag, which
# means the version string would keep reading 2.7.0 while the code moved.
# Bump this deliberately.
#
# MIT, and the repository has no license file: the text is the last section of
# its README. The grep fails the build if a new tag moves it.
# See: https://support.labjack.com/docs/exodriver-downloads-for-ud-series-linux-and-macos-
RUN git clone --depth 1 --branch v2.7.0 https://github.com/labjack/exodriver.git /tmp/exodriver \
	&& cd /tmp/exodriver/liblabjackusb \
	&& make \
	&& make install \
	&& ldconfig \
	&& mkdir -p /usr/share/licenses/lager/vendor \
	&& sed -n '/^LICENSE$/,$p' /tmp/exodriver/README > /usr/share/licenses/lager/vendor/labjack-exodriver.txt \
	&& grep -q 'Permission is hereby granted' /usr/share/licenses/lager/vendor/labjack-exodriver.txt \
	&& rm -rf /tmp/exodriver \
	&& ls /usr/local/lib/liblabjackusb.so*

# BuildKit pip download/wheel cache mount: a from-scratch rebuild reuses
# downloaded sdists and locally-built wheels (opencv, cryptography, psycopg2,
# hidapi, ...) instead of re-downloading and recompiling every time. The cache
# lives in the BuildKit mount (not the image), so `--no-cache-dir` is dropped to
# let it populate while image size stays unchanged.
#
# Werkzeug is pinned explicitly, not left to Flask. lager/python/service.py
# parses multipart with werkzeug.sansio.multipart -- it replaced
# cgi.FieldStorage, which PEP 594 removed from the stdlib in 3.13. Flask==3.0.0
# only requires Werkzeug>=3.0.0 with no ceiling, so without an explicit pin a
# from-scratch rebuild silently rides the box's file-upload path on whatever
# Werkzeug is current that day. The sansio API has been stable since 2.3; the
# cap is a tripwire for a major bump, not distrust of the library.
COPY docker/requirements-mcp.txt /tmp/requirements-mcp.txt

RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
	/usr/local/bin/python -m pip install --upgrade pip \
&& pip3 install --upgrade setuptools \
&& pip3 install wheel \
&& pip3 install \
	'bleak==0.22.2' \
	'requests==2.31.0' \
	# requests leaves certifi unpinned, so a cached layer kept whatever CA
	# bundle was current at its build. 2026.10.19 is the first release after
	# the eMudhra CA key compromise.
	'certifi>=2026.10.19' \
	'pyserial==3.5' \
	'beautifulsoup4==4.12.0' \
	'esptool==4.6.2' \
	'pytest==8.4.2' \
	'redis==4.0.2' \
	'PyYAML==6.0.3' \
	'ptyprocess==0.7.0' \
	'pexpect==4.8.0' \
	'pexpect-serial==0.1.0' \
	'pyusb==1.2.1' \
	'hidapi==0.15.0' \
	'simplejson==3.18.0' \
	'labjack-ljm==1.23.0' \
	'LabJackPython==2.3.0' \
	'pygdbmi==0.11.0.0' \
	# 38.0.4 has no cp312 wheel — every cold pip layer compiled Rust from
	# source (~2-3 min). >=42 ships manylinux wheels for python 3.12.
	'cryptography==43.0.3' \
	'psycopg2-binary==2.9.13' \
	'pyvisa-py==0.5.2' \
	'PyVISA==1.11.3' \
	'Phidget22==1.19.20240311' \
	'yubihsm[usb]==3.1.2' \
	'opencv-python-headless==4.10.0.84' \
	'git+https://github.com/Yepkit/pykush@d83ee856b4d0ea961b63b531fe4f4c533f6962f6' \
	'yoctopuce' \
	'joulescope' \
	'ppk2-api' \
	'aardvark_py' \
	'pyftdi' \
	'uldaq' \
	'Flask==3.0.0' \
	'Werkzeug>=3.0,<4' \
	'flask-socketio==5.3.5' \
	'python-socketio==5.10.0' \
	'simple-websocket==1.0.0' \
	'websockets==12.0' \
	'rich' \
	'cbor2' \
	'websocket-client>=1.6.0' \
	'git+https://github.com/Vaskivskyi/asusrouter.git@8de97bfa8ffe3efa2f6d1ec30bb95187d13ab37a' \
	# The pin that governs the running MCP service now lives in a file, so one
	# declaration serves the image, pip-audit and CI; see the file for why both
	# bounds matter. Inside this RUN on purpose: a separate layer would cost
	# one for a single requirement, and editing the file invalidates the same
	# pip layer an inline pin did.
	-r /tmp/requirements-mcp.txt

RUN git config --global http.version HTTP/1.1

# npm global-install needs a www-data-writable prefix; the default
# /usr/local is root-owned and /home/www-data/.npm doesn't exist yet. Point
# npm at a pre-created user-owned dir and put its bin on PATH so
# `npm install -g X` works from the post-start loop without sudo.
ENV NPM_CONFIG_PREFIX=/home/www-data/.npm-global
ENV PATH=/home/www-data/.npm-global/bin:${PATH}
RUN mkdir -p /home/www-data/.npm /home/www-data/.npm-global \
    && chown -R www-data:www-data /home/www-data

# Rust toolchain for box_config cargo_packages installs. Installed via rustup
# into a shared /opt/rust so the runtime user (www-data) can `cargo install`
# without writing to root's home. CARGO_HOME on PATH makes `cargo` discoverable
# by start_box.sh's `docker exec lager bash -lc "cargo install ..."` loop.
# Apt's rustc/cargo (Bookworm = 1.63) is too old for most modern crates; rustup
# pulls the current stable toolchain (~250MB) and is the standard install path.
ENV RUSTUP_HOME=/opt/rust/rustup
ENV CARGO_HOME=/opt/rust/cargo
ENV PATH=/opt/rust/cargo/bin:${PATH}
RUN mkdir -p /opt/rust \
    && wget -qO- https://sh.rustup.rs | sh -s -- -y --default-toolchain stable --no-modify-path \
    && chown -R www-data:www-data /opt/rust \
    && chmod -R 755 /opt/rust

# Bake in defmt-print as a guaranteed box capability. RTT + defmt is the core
# embedded debug workflow, and the on-box Python API (DebugNet.rtt_defmt) and
# the `lager debug ... --rtt | defmt-print` pipe both rely on it being present.
# Installed into the image (not user box_config cargo_packages) so it's always
# available regardless of operator config. The version is pinned deliberately —
# `--locked` only pins defmt-print's own Cargo.lock, NOT which release cargo
# selects, so an unpinned `cargo install` silently tracks "latest", recompiling
# (minutes) and changing decode behavior on every new release with no review.
# Bump this pin in lockstep with the defmt wire format (see crates.io/crates/
# defmt-print); operators needing a different version can still add
# `defmt-print@X.Y.Z` to box_config cargo_packages.
#
# BuildKit cache mounts persist the crate registry/git and the compiled target
# dir across rebuilds, so a from-scratch image rebuild relinks instead of
# recompiling defmt-print + its deps. The cargo *target* uses a separate dir
# (CARGO_TARGET_DIR) so only build artifacts are cached; `--root /opt/rust/cargo`
# keeps the installed binary in the real image layer (a cache mount is not part
# of the image — anything left only in the mount would vanish from the result).
RUN --mount=type=cache,target=/opt/rust/cargo/registry,sharing=locked \
    --mount=type=cache,target=/opt/rust/cargo/git,sharing=locked \
    --mount=type=cache,target=/root/.cargo-target,sharing=locked \
    CARGO_TARGET_DIR=/root/.cargo-target \
    cargo install defmt-print@1.1.0 --locked --root /opt/rust/cargo \
    && chown -R www-data:www-data /opt/rust \
    && chmod -R 755 /opt/rust

# Install user-specified packages from user_requirements.txt
COPY docker/user_requirements.txt /tmp/user_requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    pip3 install -r /tmp/user_requirements.txt

# Acroname BrainStem SDK (USB hub control). No source dependency, so it lives
# above the source COPY block — a code change must not re-run this pip install.
# See: https://pypi.org/project/brainstem/
#
# Pinned, not floated (issue #206): this layer is BuildKit-cached, so an
# unpinned install resolves whatever version is current on the day the cache
# happens to be invalidated -- two boxes built weeks apart can run different
# SDKs and behave differently (older SDKs lack discover.findAllModules, and
# the hub driver degrades around that). The pin is what makes boxes
# comparable; bump it deliberately, in its own change, against a real hub.
# /diagnose/usbhub reports the installed version as sdk_version.
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    pip3 install 'brainstem==2.12.5'

# Everything from here to the first source COPY uses nothing from the box
# source tree, so it stays ABOVE that COPY. Any layer below it is rebuilt
# whenever box code changes -- every release -- and a rebuilt layer gets a new
# digest, which every box then downloads again on its next pull. Only box
# source and the import smoke check below it belong under that line;
# test/unit/box/test_box_image_publish.py enforces it.
RUN usermod -aG dialout,plugdev,bluetooth,lpadmin,video www-data \
    && mkdir -p /var/www /etc/lager \
    && chown -R www-data:www-data /var/www /etc/lager

# Startup script that starts every box service
COPY docker/start-services.sh /usr/local/bin/start-services.sh
RUN chmod +x /usr/local/bin/start-services.sh

# Oscilloscope streaming daemon (PicoScope support)
# The daemon binary is mounted from the host at runtime via start_box.sh
# Location: /home/lagerdata/third_party/oscilloscope-daemon -> /usr/local/bin/oscilloscope-daemon
# Build instructions: cd box/oscilloscope-daemon && ./build_daemon.sh

# MCC uldaq C library -- required by uldaq Python bindings for USB-202 DAQ devices
# See: https://github.com/mccdaq/uldaq
#
# OPT-IN. Built only with `--build-arg LAGER_USB202=1`, which `lager update
# --with-usb202` passes and which start_box.sh passes on a box that carries
# /etc/lager/with_usb202. It was the single slowest step of a cold build (~35%,
# nearly five minutes on a typical box) for one instrument few boxes have, so
# the default image -- and the pre-built image boxes pull -- leaves it out. A
# box without it still imports lager's USB-202 drivers: they guard the uldaq
# import and say the library is missing only when a USB-202 net is used.
#
# Placed late, after every slow layer and just before lager's own files, with
# its ARG declared here rather than at the top: flipping the switch then
# rebuilds only this layer and the quick ones after it. Early in the file it
# took the Rust and pip layers with it (measured: 7m 38s to turn it on).
#
# Pinned to a release tag, not the default branch: an unpinned --depth 1 clone
# means two boxes built a week apart can get different library code with no
# change in this repo. v1.2.1 is upstream's latest release (Mar 2022) and is
# what the unpinned clone was already producing (libuldaq.so.1.2.1).
#
# KNOWN UPSTREAM DEFECT, deliberately NOT suppressed: this build emits ~30
# copies of one -Wstringop-overflow warning from usb/Usb9837x.cpp, where
# Cmd_ReadDevMultipleRegs writes 16-byte registers at offsets 53..469 of a
# 64-byte stack struct -- the first write already runs past the end and every
# later one is entirely outside it. GCC unrolls the loop, hence the repetition.
#
# It is a real stack overrun, not a false positive. lager's own drivers cannot
# reach it (we drive only the USB-202: io/{adc,dac,gpio}/usb202.py), but the
# uldaq Python package is installed on every box and a user script with a
# DT9837 attached could call into it. A -Wno-stringop-overflow here would hide
# a memory-safety bug rather than close it, so the warnings stay: noisy once
# per image build, and honest. Fixing it means patching upstream source at
# build time or dropping the library -- upstream has not released since 2022.
#
# flex/bison stay in this layer only (autoreconf); not needed at runtime.
#
# MIT, so the notice has to travel with the library, and the source tree does
# not stay in the image. `install` fails the build if a new tag drops LICENSE.
ARG LAGER_USB202=0
RUN if [ "$LAGER_USB202" != "1" ]; then echo "Skipping the USB-202 (uldaq) library: LAGER_USB202 is not 1"; exit 0; fi \
	&& apt-get update && apt-get install -y autoconf automake libtool libusb-1.0-0-dev flex bison \
	&& rm -rf /var/lib/apt/lists/* \
	&& git clone --depth 1 --branch v1.2.1 https://github.com/mccdaq/uldaq.git /tmp/uldaq \
	&& cd /tmp/uldaq \
	&& autoreconf -i \
	&& ./configure \
	&& make -j"$(nproc)" \
	&& make install \
	&& ldconfig \
	&& install -D -m 0644 /tmp/uldaq/LICENSE /usr/share/licenses/lager/vendor/uldaq.txt \
	&& rm -rf /tmp/uldaq

# License notices, in the image because the image is published.
#
#   /usr/share/licenses/lager/LICENSE, NOTICE     Lager's own
#   /usr/share/licenses/lager/THIRD_PARTY.md      everything installed above that
#                                                 is neither a Debian package
#                                                 nor a PyPI distribution
#   /usr/share/licenses/lager/pip/                each Python distribution's
#                                                 notice files, and INDEX.tsv
#
# The files under docker/licenses/ are copies: the build context is box/lager,
# so the LICENSE and NOTICE at the repository root are out of reach of COPY.
# test/unit/box/test_box_image_notices.py keeps the copies byte-identical, and
# fails when a vendor download above has no row in THIRD_PARTY.md.
#
# ONE RUN, and it is the last pip-aware step: every `pip install` is above it,
# so the notices cover all of them. It is above the first source COPY for the
# reason given a few lines up, and the collector's output is deterministic, so
# this layer keeps its digest from release to release while the packages do.
#
# The static files are copied AFTER the RUN. A manifest-only edit then rebuilds
# one small layer and does not run the collector again.
#
# No org.opencontainers.image.licenses label. It describes all the software in
# an image, and whether every component here may be redistributed is still
# under review (issue #532). THIRD_PARTY.md says what is known.
COPY docker/collect_pip_licenses.py /tmp/collect_pip_licenses.py
RUN python3 /tmp/collect_pip_licenses.py /usr/share/licenses/lager/pip \
    && rm -f /tmp/collect_pip_licenses.py
COPY docker/licenses/ /usr/share/licenses/lager/

# Copy Python lager package modules (grouped structure)
# All root-level .py modules (box_http_server, hardware_service, *_hs
# adapters, ble shim, …). A glob avoids per-file omission bugs when new
# top-level modules land (e.g. gpio_hs in the :9000 migration).
COPY *.py /app/lager/lager/

# Copy core subpackages
COPY binaries /app/lager/lager/binaries
COPY box_config /app/lager/lager/box_config
# console/ - shared DUT console captures (`lager console`). box_http_server
# imports it at startup, so the :9000 API does not start without it.
COPY console /app/lager/lager/console
COPY debug /app/lager/lager/debug
COPY dispatchers /app/lager/lager/dispatchers
# drivers/ — custom-driver framework (`lager drivers`); the bundles themselves
# live in /etc/lager/drivers, not in the image.
COPY drivers /app/lager/lager/drivers
# devices/ — declarative catalog of manually-assignable custom instruments
# (e.g. the RS-232 Rigol DP711). Consumed by the supply dispatcher + drivers.
COPY devices /app/lager/lager/devices
COPY exec /app/lager/lager/exec
COPY http_handlers /app/lager/lager/http_handlers
COPY instrument_wrappers /app/lager/lager/instrument_wrappers
COPY nets /app/lager/lager/nets
COPY python /app/lager/lager/python
# testing/ - measure()/check() for user scripts, and the pytest plugin that
# `lager python --pytest` loads.
COPY testing /app/lager/lager/testing
# util/ — small helpers + cross-process device locks (0.20.0+).
# Was a single util.py module pre-0.20; converted to a package so
# lager.util.device_lock could live alongside the existing helpers.
COPY util /app/lager/lager/util

# MCP server: AI agent integration
COPY mcp /app/lager/lager/mcp

# Copy grouped hardware modules
# Power group: supply, battery, solar, eload
COPY power /app/lager/lager/power
# I/O group: adc, dac, gpio
COPY io /app/lager/lager/io
# Measurement group: scope, thermocouple, watt
COPY measurement /app/lager/lager/measurement
# Protocols group: uart, ble, wifi
COPY protocols /app/lager/lager/protocols
# BluFi: ESP32 WiFi provisioning via BLE
COPY blufi /app/lager/lager/blufi
# Automation group: arm, usb_hub, webcam
COPY automation /app/lager/lager/automation
# Security group: hsm
COPY security /app/lager/lager/security
# Scope UI assets, served by box_http_server at GET /scope on :9000
COPY static /app/lager/lager/static

COPY run.sh /app

# Smoke-check: (1) every root-level module hardware_service resolves at runtime
# must import — the *_hs adapters and the lager.ble public-API shim were
# historically omitted from the COPY list and only failed on-box; (2)
# api_reference must successfully introspect every driver in _DRIVER_CLASSES.
# If a driver is renamed/moved without updating _DRIVER_CLASSES, this fails
# the build instead of silently falling back to stale docs at runtime.
RUN cd /app/lager && python3 -c "\
import importlib, logging, sys; \
logging.basicConfig(level=logging.WARNING); \
[importlib.import_module(f'lager.{m}') for m in \
 ('adc_hs','arm_hs','dac_hs','gpio_hs','thermocouple_hs','watt_hs', \
  'energy_hs','spi_hs','i2c_hs','solar_hs','hsm_hs','dmm_hs','ble','drivers.runner', \
  'protocols.ble_sniffer.dispatcher', \
  'http_handlers.drivers_handler')]; \
from lager.mcp.data import api_reference; \
missing = [nt for nt, dotted in api_reference._DRIVER_CLASSES.items() \
           if 'source_module' not in api_reference.API_REFERENCE.get(nt, {})]; \
sys.exit(f'api_reference introspection failed for: {missing}') if missing else \
print(f'api_reference: introspected {len(api_reference._DRIVER_CLASSES)} drivers OK')"

# Use tini as init system to reap zombie processes
# This prevents zombie processes from accumulating when debug tools (JLink, GDB) are started/stopped
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/start-services.sh"]

USER www-data

# Provenance labels are set by the publisher workflow
# (.github/workflows/box-image-publish.yml), which is the only thing that
# knows the tag and commit being built. A hardcoded LABEL here went stale the
# moment it was written and would be mistaken for real provenance by anything
# that checks the image before deploying it.
#
# These two are not provenance: they describe what this Dockerfile built, so
# any build carries them, and they are last so they cost no cache.
#   lager.box     marks lager's own images, so cleanup can prune only those
#                 and leave other images on the box alone.
#   lager.usb202  1 when the USB-202 library was built in. `lager update`
#                 compares it with the box's marker, so a box whose image lost
#                 the library (an older CLI rebuilt it) is rebuilt with it.
LABEL lager.box="1" lager.usb202="$LAGER_USB202"
