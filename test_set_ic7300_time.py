"""Tests for Set_IC7300_time.py.

No real serial port is opened and nothing is sent to a radio. The tests swap in:

  * a fake clock for the script's ``time`` module, so we control "now" and the
    wait for the next minute finishes instantly;
  * a fake ``serial`` (pyserial) module whose port passes commands to a fake
    radio that understands the CI-V clock commands, keeps its own date and time,
    and can be told to misbehave (stay silent, reject commands, ignore them...);
  * a fake list of serial ports and a fake "is the computer's clock synced" check.

Run with:  python -m pytest -v
"""

import calendar
import importlib.util
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("Set_IC7300_time.py")

spec = importlib.util.spec_from_file_location("set_ic7300_time", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

IC7300 = mod.find_model("IC-7300")
IC705 = mod.find_model("IC-705")

# Frequency broadcast a radio sends when CI-V Transceive is on.
TRANSCEIVE_BROADCAST = bytes([0xFE, 0xFE, 0x00, 0x94, 0x00, 0x00, 0x00, 0x07, 0x14, 0x00, 0xFD])


def bcd(n):
    return (n // 10) << 4 | (n % 10)


def time_frame(hh, mm, addr=0x94, item=b"\x00\x95"):
    return bytes([0xFE, 0xFE, addr, 0xE0, 0x1A, 0x05]) + item + bytes([bcd(hh), bcd(mm), 0xFD])


def date_frame(y, mo, d, addr=0x94, item=b"\x00\x94"):
    return (bytes([0xFE, 0xFE, addr, 0xE0, 0x1A, 0x05]) + item
            + bytes([bcd(y // 100), bcd(y % 100), bcd(mo), bcd(d), 0xFD]))


def epoch(y, mo, d, h, mi, s, frac=0.0):
    return calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0)) + frac


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------

class FakeClock:
    """Stands in for the script's ``time`` module."""

    def __init__(self, start, sleep_fraction=1.0):
        self.now = float(start)
        self.sleep_fraction = sleep_fraction  # <1 simulates sleep() waking early
        self.gmtime = time.gmtime
        self.localtime = time.gmtime  # tests may replace this to fake a time zone
        self.strftime = time.strftime

    def time(self):
        return self.now

    def sleep(self, dt):
        assert dt >= 0
        self.now += dt * self.sleep_fraction if dt > 1e-3 else dt


class SerialException(IOError):
    pass


class FakeRadio:
    """A radio on the other end of the fake port. Configure, run, then inspect."""

    def __init__(self, clock, model=IC7300):
        self.clock = clock
        self.model = model
        self.address = model.address
        self.date = (2020, 1, 1)
        self.hm = (0, 0)
        # Misbehaviour switches:
        self.silent_for = 0        # ignore this many commands before answering
        self.reject = False        # answer NG to everything
        self.ignore_sets = False   # answer OK to sets but don't change the clock
        self.echo = False          # "CI-V USB Echo Back" on
        self.before_reply = b""    # other frames that arrive before each reply
        self.fail_open = False
        self.fail_write = False
        # Records:
        self.ports = []            # FakeSerial objects opened
        self.received = []         # (clock time, frame) for each command received

    def handle(self, data):
        """Return the bytes the radio sends back for one command frame."""
        self.received.append((self.clock.now, data))
        if self.silent_for:
            self.silent_for -= 1
            return b""
        if data[:2] != b"\xFE\xFE" or data[-1] != 0xFD or data[2] != self.address:
            return b""  # not for us
        body = data[4:-1]

        def reply(b):
            return bytes([0xFE, 0xFE, 0xE0, self.address]) + b + b"\xFD"

        if self.reject or body[:2] != b"\x1A\x05":
            return reply(b"\xFA")
        item, values = body[2:4], body[4:]
        if item == self.model.time_item:
            if not values:
                return reply(body + bytes(bcd(v) for v in self.hm))
            if not self.ignore_sets:
                self.hm = (mod.from_bcd(values[0]), mod.from_bcd(values[1]))
            return reply(b"\xFB")
        if item == self.model.date_item:
            if not values:
                y, mo, d = self.date
                return reply(body + bytes([bcd(y // 100), bcd(y % 100), bcd(mo), bcd(d)]))
            if not self.ignore_sets:
                self.date = (mod.from_bcd(values[0]) * 100 + mod.from_bcd(values[1]),
                             mod.from_bcd(values[2]), mod.from_bcd(values[3]))
            return reply(b"\xFB")
        return reply(b"\xFA")

    def sets(self):
        """Commands received that set something (queries are 9 bytes long)."""
        return [f for _, f in self.received if len(f) > 9]


class FakeSerial:
    """Mimics the parts of pyserial's ``serial.Serial`` the script uses.

    Like real pyserial: passing a port to the constructor opens it at once, and
    DTR and RTS are on (True) unless turned off before the port is opened.
    """

    def __init__(self, radio, port=None, baudrate=9600, timeout=None, write_timeout=None):
        self._radio = radio
        self.port, self.baudrate = port, baudrate
        self.timeout, self.write_timeout = timeout, write_timeout
        self.dtr = self.rts = True
        self.is_open = False
        self.closed = False
        self.writes = []           # (clock time, bytes) for each write() call
        self.open_events = []      # (clock time, dtr, rts) for each open() call
        self._rx = bytearray(TRANSCEIVE_BROADCAST)  # stale data from before we connected
        radio.ports.append(self)
        if port is not None:
            self.open()

    def open(self):
        if self._radio.fail_open:
            raise SerialException(f"could not open port '{self.port}'")
        self.is_open = True
        self.open_events.append((self._radio.clock.now, self.dtr, self.rts))

    def reset_input_buffer(self):
        self._rx.clear()

    def write(self, data):
        assert self.is_open, "write() on a closed port"
        if self._radio.fail_write:
            raise SerialException("Write timeout")
        data = bytes(data)
        self.writes.append((self._radio.clock.now, data))
        if self._radio.echo:
            self._rx += data
        answer = self._radio.handle(data)
        if answer:
            self._rx += self._radio.before_reply + answer
        return len(data)

    def flush(self):
        pass

    def read_until(self, expected=b"\n"):
        # Returns what's buffered up to and including `expected`, or whatever
        # is left when it isn't there (as pyserial does when the timeout runs out).
        idx = self._rx.find(expected)
        n = len(self._rx) if idx < 0 else idx + len(expected)
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def close(self):
        self.is_open = False
        self.closed = True


def port_info(device, description="", vid=None, pid=None, serial_number=None,
              manufacturer=None, product=None, hwid=""):
    return types.SimpleNamespace(device=device, description=description, vid=vid, pid=pid,
                                 serial_number=serial_number, manufacturer=manufacturer,
                                 product=product, hwid=hwid)


# How an IC-7300 shows up on Windows (no model name, just the Silicon Labs chip;
# copied from a real one) and on Linux (the radio's name is in the USB serial number).
WINDOWS_IC7300 = port_info("COM9", "Silicon Labs CP210x USB to UART Bridge (COM9)",
                           vid=0x10C4, pid=0xEA60, manufacturer="Silicon Labs",
                           hwid="USB VID:PID=10C4:EA60 SER= LOCATION=1-2.1")
LINUX_IC7300 = port_info("/dev/ttyUSB0", "CP2102 USB to UART Bridge Controller",
                         vid=0x10C4, pid=0xEA60, serial_number="IC-7300 03001234",
                         hwid="USB VID:PID=10C4:EA60 SER=IC-7300 03001234")
OTHER_PORT = port_info("COM4", "FlexRadio Virtual Serial Port (COM4)", hwid="FABULATECH\\VSP")


@pytest.fixture
def radio(monkeypatch):
    """Install all the fakes and return a FakeRadio to configure.

    The clock starts at 2026-12-06 12:34:30 UTC (set radio.clock.now to change
    it), the computer's clock counts as synced, and one IC-7300 is plugged in.
    """
    clock = FakeClock(epoch(2026, 12, 6, 12, 34, 30))
    fake_radio = FakeRadio(clock)
    fake_radio.available_ports = [OTHER_PORT, WINDOWS_IC7300]
    fake_radio.sync_status = (mod.SYNCED, "synced to time.example")
    fake_serial = types.ModuleType("serial")
    fake_serial.Serial = lambda *a, **kw: FakeSerial(fake_radio, *a, **kw)
    fake_serial.SerialException = SerialException
    monkeypatch.setitem(sys.modules, "serial", fake_serial)
    monkeypatch.setattr(mod, "time", clock)
    monkeypatch.setattr(mod, "list_serial_ports", lambda: list(fake_radio.available_ports))
    monkeypatch.setattr(mod, "clock_sync_status", lambda: fake_radio.sync_status)
    return fake_radio


def only_port(radio):
    assert len(radio.ports) == 1, f"expected one serial port, got {len(radio.ports)}"
    return radio.ports[0]


def run(args, env=None):
    """Run main() with the given environment variables (none by default), so
    ICOM_* variables set on the machine running the tests can't leak in."""
    return mod.main(args, env or {})


# --------------------------------------------------------------------------
# Building and reading commands
# --------------------------------------------------------------------------

@pytest.mark.parametrize("hh, mm", [(0, 0), (9, 8), (12, 35), (19, 49), (23, 59)])
def test_time_frame_is_bcd_encoded(hh, mm):
    assert mod.build_frame(0x94, mod.set_time_body(IC7300, hh, mm)) == time_frame(hh, mm)


def test_date_frame_is_bcd_encoded():
    assert mod.build_frame(0x94, mod.set_date_body(IC7300, 2026, 12, 6)) == date_frame(2026, 12, 6)


@pytest.mark.parametrize("hh, mm", [(24, 0), (-1, 0), (12, 60), (12, -1)])
def test_rejects_invalid_time(hh, mm):
    with pytest.raises(ValueError):
        mod.set_time_body(IC7300, hh, mm)


@pytest.mark.parametrize("ymd", [(1999, 1, 1), (2100, 1, 1), (2026, 13, 1), (2026, 1, 0)])
def test_rejects_invalid_date(ymd):
    with pytest.raises(ValueError):
        mod.set_date_body(IC7300, *ymd)


def test_from_bcd():
    assert mod.from_bcd(0x59) == 59
    with pytest.raises(ValueError):
        mod.from_bcd(0x5A)


@pytest.mark.parametrize("name, expected", [
    ("IC-7300", "IC-7300"), ("ic7300", "IC-7300"), ("7300", "IC-7300"),
    ("IC-7300MK2", "IC-7300MK2"), ("ic 705", "IC-705"), ("IC-7850", "IC-7851"),
    ("9700", "IC-9700"),
])
def test_find_model(name, expected):
    assert mod.find_model(name).name == expected


def test_find_model_unknown():
    with pytest.raises(ValueError, match="unknown model"):
        mod.find_model("FT-991")


def test_model_table_matches_hamlib():
    # Default addresses and date/time menu items, as checked against Hamlib.
    table = {m.name: (m.address, m.date_item.hex(), m.time_item.hex()) for m in mod.MODELS}
    assert table == {
        "IC-7300": (0x94, "0094", "0095"),
        "IC-7300MK2": (0xB6, "0132", "0133"),
        "IC-705": (0xA4, "0165", "0166"),
        "IC-905": (0xAC, "0176", "0177"),
        "IC-9700": (0xA2, "0179", "0180"),
        "IC-7610": (0x98, "0158", "0159"),
        "IC-7100": (0x88, "0120", "0121"),
        "IC-7851": (0x8E, "0094", "0095"),
    }


# --------------------------------------------------------------------------
# Working out the radio's date and time
# --------------------------------------------------------------------------

@pytest.mark.parametrize("utc, offset, expected", [
    ((2026, 12, 6, 12, 35), 0, (2026, 12, 6, 12, 35)),
    ((2026, 12, 6, 2, 10), -5, (2026, 12, 5, 21, 10)),     # back past midnight
    ((2026, 12, 6, 22, 10), 5, (2026, 12, 7, 3, 10)),      # forward past midnight
    ((2026, 12, 31, 23, 0), 1, (2027, 1, 1, 0, 0)),        # into a new year
    ((2026, 12, 6, 4, 0), 5.5, (2026, 12, 6, 9, 30)),      # India
    ((2026, 12, 6, 4, 0), 5.75, (2026, 12, 6, 9, 45)),     # Nepal
    ((2028, 2, 28, 23, 30), 1, (2028, 2, 29, 0, 30)),      # leap day
])
def test_radio_datetime_applies_offset_and_wraps(utc, offset, expected):
    t = mod.radio_datetime(epoch(*utc, 0), offset)
    assert (t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min) == expected


def test_radio_datetime_none_uses_local_time_zone(radio):
    radio.clock.localtime = lambda secs: time.gmtime(secs + 3600)  # pretend UTC+1
    t = mod.radio_datetime(epoch(2026, 12, 6, 12, 0, 0), None)
    assert (t.tm_hour, t.tm_min) == (13, 0)


# --------------------------------------------------------------------------
# Waiting for the next minute
# --------------------------------------------------------------------------

@pytest.mark.parametrize("start, expected", [
    (epoch(2026, 12, 6, 12, 34, 30), epoch(2026, 12, 6, 12, 35, 0)),
    (epoch(2026, 12, 6, 12, 34, 0), epoch(2026, 12, 6, 12, 35, 0)),   # exactly on a minute
    (epoch(2026, 12, 6, 12, 34, 59, 0.999), epoch(2026, 12, 6, 12, 35, 0)),
    (epoch(2026, 12, 6, 23, 59, 30), epoch(2026, 12, 7, 0, 0, 0)),
])
def test_waits_for_next_minute(radio, start, expected):
    radio.clock.now = start
    woke = mod.wait_for_next_minute()
    assert woke == pytest.approx(expected) and woke >= expected


def test_keeps_waiting_if_sleep_returns_early(radio):
    radio.clock.sleep_fraction = 0.5
    assert mod.wait_for_next_minute() >= epoch(2026, 12, 6, 12, 35, 0)


# --------------------------------------------------------------------------
# Setting the clock (whole run against the fake radio)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("start, date, hm", [
    ((2026, 12, 6, 12, 34, 30), (2026, 12, 6), (12, 35)),
    ((2026, 12, 6, 12, 59, 30), (2026, 12, 6), (13, 0)),    # into the next hour
    ((2026, 12, 6, 23, 59, 30), (2026, 12, 7), (0, 0)),     # past midnight: date changes too
    ((2026, 12, 31, 23, 59, 30), (2027, 1, 1), (0, 0)),     # new year
    ((2026, 12, 6, 12, 34, 0), (2026, 12, 6), (12, 35)),    # started exactly on the minute
])
def test_sets_date_and_time(radio, start, date, hm, capsys):
    radio.clock.now = epoch(*start)
    assert run([]) == 0
    assert (radio.date, radio.hm) == (date, hm)
    assert radio.sets() == [time_frame(*hm), date_frame(*date)]
    assert f"set to {mod.format_date(date)} {hm[0]:02d}:{hm[1]:02d} (UTC) and checked" \
        in capsys.readouterr().out


def test_time_is_sent_first_at_second_zero(radio):
    assert run([]) == 0
    sent_at, first = radio.received[0]
    assert first == time_frame(12, 35)
    assert sent_at == epoch(2026, 12, 6, 12, 35, 0)


def test_no_date_sets_only_the_time(radio, capsys):
    assert run(["--no-date"]) == 0
    assert radio.hm == (12, 35) and radio.date == (2020, 1, 1)
    assert radio.sets() == [time_frame(12, 35)]
    assert "Radio time set to 12:35" in capsys.readouterr().out


def test_each_command_is_one_complete_write(radio):
    run([])
    for _, data in only_port(radio).writes:
        assert data[:2] == b"\xFE\xFE" and data[-1] == 0xFD and data.count(0xFD) == 1


def test_opens_port_with_dtr_and_rts_off(radio):
    run([])
    for _, dtr, rts in only_port(radio).open_events:
        assert dtr is False and rts is False


def test_closes_port(radio):
    run([])
    port = only_port(radio)
    assert port.closed and port.timeout and port.write_timeout


def test_command_line_overrides_port_and_baud(radio):
    run(["--port", "/dev/ttyUSB0", "--baud", "19200"])
    port = only_port(radio)
    assert (port.port, port.baudrate) == ("/dev/ttyUSB0", 19200)


@pytest.mark.parametrize("args, start, date, hm", [
    (["--offset", "-5"], (2026, 12, 6, 2, 10, 30), (2026, 12, 5), (21, 11)),
    (["--offset", "5"], (2026, 12, 6, 22, 10, 30), (2026, 12, 7), (3, 11)),
    (["--offset", "5.5"], (2026, 12, 6, 4, 0, 30), (2026, 12, 6), (9, 31)),
])
def test_offset(radio, args, start, date, hm):
    radio.clock.now = epoch(*start)
    assert run(args) == 0
    assert (radio.date, radio.hm) == (date, hm)


def test_local_time(radio):
    radio.clock.localtime = lambda secs: time.gmtime(secs - 5 * 3600)  # pretend UTC-5
    assert run(["--local"]) == 0
    assert radio.hm == (7, 35)


def test_other_model_uses_its_commands_and_address(radio):
    radio.model, radio.address = IC705, IC705.address
    assert run(["--model", "IC-705", "--port", "COM3"]) == 0
    assert radio.sets() == [time_frame(12, 35, addr=0xA4, item=b"\x01\x66"),
                            date_frame(2026, 12, 6, addr=0xA4, item=b"\x01\x65")]


def test_address_overrides_model_default(radio):
    radio.address = 0x70
    assert run(["--address", "70"]) == 0
    assert radio.sets()[0][2] == 0x70


# --------------------------------------------------------------------------
# Replies, retries and checking the clock afterwards
# --------------------------------------------------------------------------

def test_works_with_echo_back_on(radio):
    radio.echo = True
    assert run([]) == 0


def test_works_with_transceive_broadcasts(radio):
    radio.before_reply = TRANSCEIVE_BROADCAST * 2
    assert run([]) == 0


def test_retries_at_next_minute_when_radio_does_not_answer(radio, capsys):
    radio.silent_for = 1
    assert run([]) == 0
    assert radio.hm == (12, 36)  # the first attempt, at 12:35, got no reply
    assert "Trying again at the start of the next minute" in capsys.readouterr().out


def test_gives_up_after_retries(radio, capsys):
    radio.silent_for = 100
    assert run(["--retries", "2"]) == 1
    sends = [t for t, _ in radio.received]
    assert len(sends) == 3 and all(t % 60 == 0 for t in sends)
    assert "No reply from the radio" in capsys.readouterr().err
    assert only_port(radio).closed


def test_no_retries(radio):
    radio.silent_for = 1
    assert run(["--retries", "0"]) == 1


def test_rejected_command_is_not_retried(radio, capsys):
    radio.reject = True
    assert run([]) == 1
    assert len(radio.received) == 1
    err = capsys.readouterr().err
    assert "rejected the time" in err and "IC-7300" in err


def test_wrong_readback_is_detected(radio, capsys):
    radio.ignore_sets = True
    assert run(["--retries", "0"]) == 1
    assert "reads back 00:00 instead of 12:35" in capsys.readouterr().err


def test_reply_for_another_radio_is_ignored(radio):
    radio.address = 0x98  # the radio at 0x98 ignores commands for 0x94
    assert run(["--retries", "0"]) == 1


# --------------------------------------------------------------------------
# Checking the computer's clock first
# --------------------------------------------------------------------------

def test_refuses_when_computer_clock_not_synced(radio, capsys):
    radio.sync_status = (mod.NOT_SYNCED, "the Windows Time service isn't running")
    assert run([]) == 1
    assert radio.ports == []
    err = capsys.readouterr().err
    assert "Windows Time service" in err and "--no-clock-check" in err


def test_no_clock_check_skips_it(radio):
    radio.sync_status = (mod.NOT_SYNCED, "not synced")
    assert run(["--no-clock-check"]) == 0


def test_unknown_clock_status_notes_and_continues(radio, capsys):
    radio.sync_status = (mod.UNKNOWN, "there's no check for darwin")
    assert run([]) == 0
    assert "couldn't check" in capsys.readouterr().out


# Real output from `w32tm /query /status` (trimmed), and failure cases.
W32TM_SYNCED = """Leap Indicator: 0(no warning)
Stratum: 2 (secondary reference - syncd by (S)NTP)
Last Successful Sync Time: 12/6/2026 11:10:51 AM
Source: time.google.com,0x9
"""
W32TM_CMOS = """Leap Indicator: 3(not synchronized)
Stratum: 0 (unspecified)
Last Successful Sync Time: unspecified
Source: Local CMOS Clock
"""
W32TM_STOPPED = "The following error occurred: The service has not been started. (0x80070426)\n"


@pytest.mark.parametrize("output, status", [
    (W32TM_SYNCED, mod.SYNCED),
    (W32TM_CMOS, mod.NOT_SYNCED),
    (W32TM_STOPPED, mod.NOT_SYNCED),
    ("Zeitquelle: irgendwas\n", mod.UNKNOWN),   # other-language output
])
def test_windows_sync_status(output, status):
    assert mod.windows_sync_status(output)[0] == status


def test_windows_sync_status_names_the_source():
    assert mod.windows_sync_status(W32TM_SYNCED)[1] == "synced to time.google.com"


@pytest.mark.parametrize("output, status", [
    ("yes\n", mod.SYNCED), ("no\n", mod.NOT_SYNCED), ("", mod.UNKNOWN),
])
def test_linux_sync_status(output, status):
    assert mod.linux_sync_status(output)[0] == status


def test_clock_sync_status_handles_missing_command(monkeypatch):
    def missing(*a, **kw):
        raise FileNotFoundError("not found")
    monkeypatch.setattr(mod.subprocess, "run", missing)
    monkeypatch.setattr(mod.sys, "platform", "linux")
    assert mod.clock_sync_status()[0] == mod.UNKNOWN


def test_clock_sync_status_other_platforms(monkeypatch):
    monkeypatch.setattr(mod.sys, "platform", "darwin")
    assert mod.clock_sync_status()[0] == mod.UNKNOWN


# --------------------------------------------------------------------------
# Finding the radio's port
# --------------------------------------------------------------------------

def test_auto_finds_port_by_usb_chip(radio, capsys):
    assert run([]) == 0
    assert only_port(radio).port == "COM9"
    assert "Using COM9 for the IC-7300" in capsys.readouterr().out


def test_auto_prefers_port_naming_the_model(radio):
    radio.available_ports = [WINDOWS_IC7300, LINUX_IC7300]
    assert run([]) == 0
    assert only_port(radio).port == "/dev/ttyUSB0"


def test_auto_does_not_pick_another_models_port(radio, capsys):
    radio.available_ports = [port_info("/dev/ttyUSB1", vid=0x10C4, serial_number="IC-9700 12345")]
    assert run([]) == 1
    assert "Couldn't find the IC-7300" in capsys.readouterr().err


def test_ic7300_and_mk2_ports_are_told_apart():
    mk2 = port_info("/dev/ttyUSB1", vid=0x10C4, serial_number="IC-7300MK2 12345")
    assert mod.model_for_port(mk2).name == "IC-7300MK2"
    assert mod.model_for_port(LINUX_IC7300).name == "IC-7300"


def test_auto_with_two_candidates_asks_for_port(radio, capsys):
    radio.available_ports = [WINDOWS_IC7300, port_info("COM12", vid=0x10C4)]
    assert run([]) == 1
    err = capsys.readouterr().err
    assert "More than one port" in err and "COM9, COM12" in err
    assert radio.ports == []


def test_auto_with_no_candidates(radio, capsys):
    radio.available_ports = [OTHER_PORT]
    assert run([]) == 1
    assert "--list-ports" in capsys.readouterr().err


def test_list_ports(radio, capsys):
    radio.available_ports = [OTHER_PORT, WINDOWS_IC7300, LINUX_IC7300]
    assert run(["--list-ports"]) == 0
    out = capsys.readouterr().out
    assert "COM4: FlexRadio" in out
    assert "COM9:" in out and "possibly an Icom radio" in out
    assert "/dev/ttyUSB0:" in out and "looks like an IC-7300" in out
    assert radio.ports == []


def test_ports_sort_in_number_order():
    assert sorted(["COM10", "COM4", "COM9"], key=mod.natural_key) == ["COM4", "COM9", "COM10"]


# --------------------------------------------------------------------------
# --show, --quiet, --dry-run, --list-models
# --------------------------------------------------------------------------

def test_show_reads_radio_clock_without_changing_it(radio, capsys):
    radio.date, radio.hm = (2026, 12, 5), (23, 58)
    assert run(["--show"]) == 0
    out = capsys.readouterr().out
    assert "Radio:    2026-12-05 23:58" in out
    assert "Computer: 2026-12-06 12:34:30 (UTC)" in out
    assert radio.sets() == []
    assert radio.received[0][0] == epoch(2026, 12, 6, 12, 34, 30)  # didn't wait


def test_show_does_not_need_synced_clock(radio):
    radio.sync_status = (mod.NOT_SYNCED, "not synced")
    assert run(["--show"]) == 0


def test_show_no_reply(radio, capsys):
    radio.silent_for = 100
    assert run(["--show"]) == 1
    assert "No reply from the radio when reading its time" in capsys.readouterr().err


def test_quiet_prints_nothing_on_success(radio, capsys):
    radio.sync_status = (mod.UNKNOWN, "no check")
    assert run(["--quiet"]) == 0
    assert capsys.readouterr() == ("", "")


def test_quiet_still_prints_errors(radio, capsys):
    radio.reject = True
    assert run(["--quiet"]) == 1
    assert "rejected" in capsys.readouterr().err


def test_dry_run_does_not_open_port(radio, capsys):
    assert run(["--dry-run"]) == 0
    assert radio.ports == []
    out = capsys.readouterr().out
    assert "2026-12-06 12:34" in out
    assert time_frame(12, 34).hex(" ").upper() in out
    assert date_frame(2026, 12, 6).hex(" ").upper() in out


def test_list_models(radio, capsys):
    assert run(["--list-models"]) == 0
    out = capsys.readouterr().out
    assert all(m.name in out for m in mod.MODELS)


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

def test_reports_port_that_wont_open(radio, capsys):
    radio.fail_open = True
    assert run(["--port", "COM9"]) == 1
    err = capsys.readouterr().err
    assert "Couldn't open serial port COM9" in err and "another program" in err


def test_reports_write_timeout_and_closes_port(radio, capsys):
    radio.fail_write = True
    assert run([]) == 1
    assert "Serial port error" in capsys.readouterr().err
    assert only_port(radio).closed


def test_reports_missing_pyserial(radio, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "serial", None)  # makes `import serial` fail
    assert run(["--port", "COM9"]) == 1
    assert "pip install -r requirements.txt" in capsys.readouterr().err


def test_ctrl_c_while_waiting_closes_port(radio):
    def interrupted(dt):
        raise KeyboardInterrupt
    radio.clock.sleep = interrupted
    assert run([]) == 130
    assert only_port(radio).closed and only_port(radio).writes == []


# --------------------------------------------------------------------------
# Settings: command line, environment variables, and their precedence
# --------------------------------------------------------------------------

@pytest.mark.parametrize("args, message", [
    (["--offset", "-13"], "offset must be between"),
    (["--offset", "15"], "offset must be between"),
    (["--offset", "east"], "offset must be a number"),
    (["--baud", "12345"], "baud rate must be one of"),
    (["--baud", "fast"], "baud rate must be a whole number"),
    (["--address", "E0"], "CI-V address must be between"),
    (["--address", "zz"], "CI-V address must be hexadecimal"),
    (["--port", ""], "serial port can't be empty"),
    (["--model", "FT-991"], "unknown model"),
    (["--retries", "-1"], "retries must be between"),
    (["--offset", "1", "--local"], "not allowed with"),
    (["--show", "--dry-run"], "not allowed with"),
])
def test_rejects_bad_command_line_values_without_opening_port(radio, args, message, capsys):
    with pytest.raises(SystemExit) as exc:
        run(args)
    assert exc.value.code == 2
    assert radio.ports == []
    assert message in capsys.readouterr().err


def test_environment_overrides_file_defaults(radio):
    radio.clock.now = epoch(2026, 12, 6, 2, 10, 30)
    radio.model, radio.address = IC705, 0x70
    env = {"ICOM_PORT": "/dev/ttyUSB1", "ICOM_BAUD": "9600", "ICOM_OFFSET": "-5",
           "ICOM_ADDRESS": "70", "ICOM_MODEL": "IC-705"}
    assert run([], env) == 0
    port = only_port(radio)
    assert (port.port, port.baudrate) == ("/dev/ttyUSB1", 9600)
    assert radio.sets()[0] == time_frame(21, 11, addr=0x70, item=b"\x01\x66")


def test_command_line_overrides_environment(radio):
    env = {"ICOM_PORT": "/dev/ttyUSB1", "ICOM_BAUD": "9600", "ICOM_OFFSET": "-5",
           "ICOM_ADDRESS": "70", "ICOM_MODEL": "IC-705"}
    assert run(["--port", "COM3", "--baud", "38400", "--offset", "0",
                "--address", "94", "--model", "IC-7300"], env) == 0
    port = only_port(radio)
    assert (port.port, port.baudrate) == ("COM3", 38400)
    assert radio.sets()[0] == time_frame(12, 35)


def test_address_default_keyword_restores_model_default(radio):
    assert run(["--address", "default"], {"ICOM_ADDRESS": "70"}) == 0
    assert radio.sets()[0][2] == 0x94


def test_local_flag_overrides_environment_offset(radio):
    radio.clock.localtime = lambda secs: time.gmtime(secs + 3600)  # pretend UTC+1
    assert run(["--local"], {"ICOM_OFFSET": "-5"}) == 0
    assert radio.hm == (13, 35)


@pytest.mark.parametrize("text", ["local", "LOCAL", "none", " local "])
def test_environment_offset_local(radio, text):
    radio.clock.localtime = lambda secs: time.gmtime(secs + 3600)  # pretend UTC+1
    assert run([], {"ICOM_OFFSET": text}) == 0
    assert radio.hm == (13, 35)


def test_empty_environment_variables_are_ignored(radio):
    env = {"ICOM_PORT": "", "ICOM_BAUD": "  ", "ICOM_OFFSET": "", "ICOM_ADDRESS": "",
           "ICOM_MODEL": ""}
    assert run([], env) == 0
    port = only_port(radio)
    assert (port.port, port.baudrate) == ("COM9", mod.baudrate)


@pytest.mark.parametrize("text", ["94", "0x94", "0X94", "94h", "94H", " 94 "])
def test_address_formats(text):
    assert mod.parse_address(text) == 0x94


@pytest.mark.parametrize("env, var", [
    ({"ICOM_BAUD": "9601"}, "ICOM_BAUD"),
    ({"ICOM_OFFSET": "+20"}, "ICOM_OFFSET"),
    ({"ICOM_OFFSET": "EST"}, "ICOM_OFFSET"),
    ({"ICOM_ADDRESS": "0xFF"}, "ICOM_ADDRESS"),
    ({"ICOM_MODEL": "TS-890"}, "ICOM_MODEL"),
])
def test_bad_environment_value_names_the_variable(radio, env, var, capsys):
    with pytest.raises(SystemExit) as exc:
        run([], env)
    assert exc.value.code == 2
    assert radio.ports == []
    assert f"environment variable {var}" in capsys.readouterr().err


def test_bad_environment_value_is_reported_even_if_overridden(radio):
    # Reported even when the option is given, so a broken setting doesn't go unnoticed.
    with pytest.raises(SystemExit):
        run(["--baud", "9600"], {"ICOM_BAUD": "oops"})


def test_bad_file_default_is_reported(radio, monkeypatch, capsys):
    monkeypatch.setattr(mod, "radio_model", "IC-1234")
    with pytest.raises(SystemExit):
        run([])
    assert "Settings section" in capsys.readouterr().err


def test_help_shows_effective_defaults(radio, capsys):
    with pytest.raises(SystemExit):
        run(["--help"], {"ICOM_PORT": "/dev/ttyACM0", "ICOM_OFFSET": "local",
                         "ICOM_MODEL": "705"})
    out = " ".join(capsys.readouterr().out.split())
    assert "default: /dev/ttyACM0" in out and "default: local" in out
    assert "default: IC-705" in out and "default: model's default" in out


# --------------------------------------------------------------------------
# Running as a program
# --------------------------------------------------------------------------

def test_runs_as_a_program():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ICOM_")}
    result = subprocess.run([sys.executable, str(SCRIPT), "--dry-run"],
                            capture_output=True, text=True, timeout=30, env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("Would set the IC-7300")
