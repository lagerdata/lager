# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""ConsoleBuffer: lines, cursors, eviction, partial lines and waiting readers."""

import re
import threading
import time

from lager.console.buffer import ConsoleBuffer


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _buf(**kw):
    mono = kw.pop('mono', None) or Clock()
    return ConsoleBuffer(clock=lambda: 1_700_000_000 + mono.now, monotonic=mono, **kw), mono


def texts(result):
    return [line.text for line in result.lines]


def test_lines_get_increasing_cursors_and_crlf_is_one_ending():
    buf, _ = _buf()
    buf.feed(b'boot\r\nversion 1.2\nready\r')
    r = buf.read()
    assert texts(r) == ['boot', 'version 1.2', 'ready']
    assert [line.seq for line in r.lines] == [0, 1, 2]
    assert r.next_cursor == 3 and not r.truncated


def test_a_line_split_across_feeds_is_one_line():
    buf, _ = _buf()
    buf.feed(b'hel')
    buf.feed(b'lo\r')
    buf.feed(b'\nnext\n')
    assert texts(buf.read()) == ['hello', 'next']


def test_since_continues_where_the_last_read_stopped():
    buf, _ = _buf()
    buf.feed(b'a\nb\n')
    first = buf.read()
    buf.feed(b'c\n')
    second = buf.read(first.next_cursor)
    assert texts(second) == ['c']


def test_two_readers_see_the_same_lines_independently():
    buf, _ = _buf()
    buf.feed(b'one\ntwo\n')
    assert texts(buf.read(0)) == texts(buf.read(0)) == ['one', 'two']


def test_eviction_reports_truncated_and_skips_to_the_oldest_line_held():
    buf, _ = _buf(max_bytes=20)
    for i in range(10):
        buf.feed(f'line{i}\n'.encode())
    r = buf.read(0)
    assert r.truncated
    assert r.lines[0].seq == buf.first_seq > 0
    assert texts(r)[-1] == 'line9'


def test_a_partial_line_is_released_after_the_idle_time():
    buf, mono = _buf(partial_flush_s=0.2)
    buf.feed(b'login: ')
    assert not buf.flush_partial()
    mono.now += 0.3
    assert buf.flush_partial()
    r = buf.read()
    assert texts(r) == ['login: '] and r.lines[0].partial


def test_until_stops_at_the_matching_line():
    buf, _ = _buf()
    buf.feed(b'boot\nBooted in 12 ms\nafter\n')
    r = buf.read(0, until=re.compile(r'Booted in (\d+)'))
    assert r.reason == 'matched' and texts(r) == ['boot', 'Booted in 12 ms']
    assert r.next_cursor == 2


def test_max_lines():
    buf, _ = _buf()
    buf.feed(b'a\nb\nc\n')
    r = buf.read(0, max_lines=2)
    assert r.reason == 'max_lines' and texts(r) == ['a', 'b'] and r.next_cursor == 2


def test_cursor_for_age():
    buf, mono = _buf()
    buf.feed(b'old\n')
    mono.now += 60
    buf.feed(b'new\n')
    assert texts(buf.read(buf.cursor_for_age(30))) == ['new']
    assert texts(buf.read(buf.cursor_for_age(120))) == ['old', 'new']


def test_a_waiting_reader_wakes_on_the_matching_line():
    buf = ConsoleBuffer()
    got = {}

    def reader():
        got['r'] = buf.read(buf.next_seq, until=re.compile('READY'), timeout=5)

    t = threading.Thread(target=reader)
    t.start()
    time.sleep(0.05)
    buf.feed(b'booting\n')
    buf.feed(b'READY\n')
    t.join(2)
    assert not t.is_alive()
    assert got['r'].reason == 'matched' and texts(got['r']) == ['booting', 'READY']


def test_a_timed_out_read_returns_what_arrived():
    buf = ConsoleBuffer()
    buf.feed(b'x\n')
    start = time.monotonic()
    r = buf.read(0, until=re.compile('never'), timeout=0.2)
    assert r.reason == 'timeout' and texts(r) == ['x']
    assert time.monotonic() - start >= 0.15


def test_close_wakes_readers():
    buf = ConsoleBuffer()
    got = {}
    t = threading.Thread(target=lambda: got.setdefault('r', buf.read(0, timeout=5)))
    t.start()
    time.sleep(0.05)
    buf.close()
    t.join(2)
    assert got['r'].reason == 'closed'


def test_mark_inserts_a_lager_note():
    buf, _ = _buf()
    buf.mark('capture paused: lager uart')
    assert texts(buf.read()) == ['[lager] capture paused: lager uart']


def test_a_future_cursor_is_clamped_to_now():
    buf, _ = _buf()
    buf.feed(b'a\n')
    r = buf.read(99)
    assert r.lines == [] and r.next_cursor == 1


def test_invalid_utf8_is_replaced_not_raised():
    buf, _ = _buf()
    buf.feed(b'\xff\xfeok\n')
    assert texts(buf.read())[0].endswith('ok')
