# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
lager.webcam

Webcam streaming service for box devices.
"""

import os

from .service import WebcamService, get_active_streams, start_stream, stop_stream, get_stream_info, rename_stream, stream_host

if os.environ.get("LAGER_HOSTLINK") == "1":
    # This container cannot see the cameras; the host agent runs the streams.
    from ...hostlink.webcam_proxy import (  # noqa: F811
        get_active_streams, get_stream_info, rename_stream, start_stream, stop_stream,
        stream_host)

__all__ = [
    'WebcamService',
    'get_active_streams',
    'start_stream',
    'stop_stream',
    'get_stream_info',
    'rename_stream',
    'stream_host',
]
