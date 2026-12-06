#!/usr/bin/env python3
#
# IC-7300 time sync by Kevin Loughin, KB9RLW. June 2019
# Ver. 2.0 (December 2026): reads UTC directly, fixes minute/hour rollover and
# time zone offset bugs, keeps DTR/RTS off so opening the port can't key the
# transmitter, sends whole commands and checks the radio's reply, and takes
# settings from environment variables and command-line options.
# Ver. 3.0 (December 2026): sets the date too, reads the clock back to check it,
# checks the computer's clock is synced first, finds the radio's port by
# itself, retries, adds --show and --quiet, and supports other Icom models.
"""Set an Icom radio's clock (date and time) from this computer's clock over CI-V.

The script opens the radio's serial port, waits for the start of the next
minute (up to 60 seconds), sends the radio the time and date, then reads the
clock back to check it. The radio's clock can only be set to the minute, which
is why the script waits: sent exactly as a minute starts, the radio ends up
within a fraction of a second of this computer's clock.

Usage examples:
    python Set_IC7300_time.py                   # set the clock
    python Set_IC7300_time.py --show            # show the radio's date and time
    python Set_IC7300_time.py --dry-run         # show the commands, send nothing
    python Set_IC7300_time.py --list-ports      # list serial ports
    python Set_IC7300_time.py --port COM3 --offset -5 --model IC-705

Each setting can come from three places. Later ones win:
    1. the defaults in the Settings section below
    2. environment variables: ICOM_PORT, ICOM_BAUD, ICOM_OFFSET, ICOM_ADDRESS, ICOM_MODEL
    3. command-line options: --port, --baud, --offset / --local, --address, --model
Run with --help for all options.
"""

import argparse
import os
import re
import subprocess
import sys
import time
from collections import namedtuple

# ---------------------------------------------------------------------------
# Settings. Change these to match your setup, or override them with
# environment variables or command-line options (see above).
# ---------------------------------------------------------------------------
serialport = "auto"   # Radio's serial port, e.g. "COM3" (Windows) or "/dev/ttyUSB0"
                      # (Linux). "auto" finds the radio's USB port by itself.
baudrate = 115200     # Must match the radio's "CI-V USB Baud Rate" menu setting.
gmtoffset = 0         # Hours to add to UTC for the radio's clock. 0 keeps the radio
                      # on UTC (recommended). Fractions work, e.g. 5.5 for India.
                      # Set to None to use this computer's local time zone instead
                      # (follows daylight saving time automatically).
radio_model = "IC-7300"  # Radio model; run with --list-models to see the choices.
radio_address = None  # Radio's "CI-V Address", e.g. 0x94. None uses the model's
                      # factory default.

# ---------------------------------------------------------------------------
# Radio models. Default CI-V address and the menu items that hold the date and
# time, as used by Hamlib (github.com/Hamlib/Hamlib, rigs/icom/*.c).
# ---------------------------------------------------------------------------
Model = namedtuple("Model", "name address date_item time_item")
MODELS = (
    Model("IC-7300", 0x94, b"\x00\x94", b"\x00\x95"),
    Model("IC-7300MK2", 0xB6, b"\x01\x32", b"\x01\x33"),
    Model("IC-705", 0xA4, b"\x01\x65", b"\x01\x66"),
    Model("IC-905", 0xAC, b"\x01\x76", b"\x01\x77"),
    Model("IC-9700", 0xA2, b"\x01\x79", b"\x01\x80"),
    Model("IC-7610", 0x98, b"\x01\x58", b"\x01\x59"),
    Model("IC-7100", 0x88, b"\x01\x20", b"\x01\x21"),
    Model("IC-7851", 0x8E, b"\x00\x94", b"\x00\x95"),  # also the IC-7850
)
MODEL_ALIASES = {"IC7850": "IC-7851", "IC785X": "IC-7851"}

# USB vendor IDs of the serial chips in Icom radios, used when looking for the
# radio's port: Silicon Labs CP210x (IC-7300, IC-7610, IC-9700 and others) and Icom.
USB_VENDOR_IDS = {0x10C4: "Silicon Labs", 0x0C26: "Icom"}

# ---------------------------------------------------------------------------
# CI-V protocol constants
# ---------------------------------------------------------------------------
CONTROLLER_ADDRESS = 0xE0     # Address this computer uses on the CI-V bus.
PREAMBLE = b"\xFE\xFE"
END = 0xFD
OK = 0xFB
NG = 0xFA
CMD_MENU = b"\x1A\x05"        # Read or set a menu item.

MIN_OFFSET, MAX_OFFSET = -12, 14                          # Real-world UTC offsets.
BAUD_RATES = (4800, 9600, 19200, 38400, 57600, 115200)    # Icom CI-V baud rates.
MIN_ADDRESS, MAX_ADDRESS = 0x01, 0xDF                     # Valid CI-V radio addresses.
MIN_YEAR, MAX_YEAR = 2000, 2099                           # Dates Icom radios accept.

ENV_PORT = "ICOM_PORT"
ENV_BAUD = "ICOM_BAUD"
ENV_OFFSET = "ICOM_OFFSET"
ENV_ADDRESS = "ICOM_ADDRESS"
ENV_MODEL = "ICOM_MODEL"


class RadioError(Exception):
    """A problem talking to the radio, with a message meant for the user."""


class TryAgain(RadioError):
    """A problem that may go away on a second attempt (no reply, wrong readback)."""


# ---------------------------------------------------------------------------
# Building and reading CI-V commands
# ---------------------------------------------------------------------------

def to_bcd(n):
    """Encode 0-99 as one packed-BCD byte (e.g. 59 -> 0x59), as CI-V expects."""
    if not 0 <= n <= 99:
        raise ValueError(f"{n} can't be encoded as one BCD byte")
    return (n // 10) << 4 | (n % 10)


def from_bcd(byte):
    """Decode one packed-BCD byte (e.g. 0x59 -> 59)."""
    high, low = byte >> 4, byte & 0x0F
    if high > 9 or low > 9:
        raise ValueError(f"0x{byte:02X} is not a BCD byte")
    return high * 10 + low


def build_frame(radio, body):
    """Wrap a command body into a complete CI-V frame addressed to the radio."""
    return PREAMBLE + bytes([radio, CONTROLLER_ADDRESS]) + body + bytes([END])


def set_time_body(model, hour, minute):
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid time {hour}:{minute}")
    return CMD_MENU + model.time_item + bytes([to_bcd(hour), to_bcd(minute)])


def set_date_body(model, year, month, day):
    if not (MIN_YEAR <= year <= MAX_YEAR and 1 <= month <= 12 and 1 <= day <= 31):
        raise ValueError(f"invalid date {year}-{month}-{day}")
    return CMD_MENU + model.date_item + bytes(
        [to_bcd(year // 100), to_bcd(year % 100), to_bcd(month), to_bcd(day)])


def query_body(item):
    """Command body that asks the radio for a menu item's current value."""
    return CMD_MENU + item


def parse_item_reply(body, item, length):
    """Return the BCD-decoded data bytes of a reply to query_body(item)."""
    prefix = CMD_MENU + item
    if body is None or not body.startswith(prefix) or len(body) != len(prefix) + length:
        return None
    try:
        return [from_bcd(b) for b in body[len(prefix):]]
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------

def radio_datetime(epoch_seconds, offset_hours):
    """Return the date and time (a struct_time) the radio should show at that moment.

    offset_hours is added to UTC; None means use this computer's local time zone.
    """
    if offset_hours is None:
        return time.localtime(epoch_seconds)
    return time.gmtime(epoch_seconds + offset_hours * 3600)


def describe_zone(offset_hours):
    if offset_hours is None:
        return "this computer's local time"
    if offset_hours == 0:
        return "UTC"
    return f"UTC{offset_hours:+g}"


def wait_for_next_minute():
    """Sleep until the start of the next minute and return the time on waking.

    Always waits for the *next* minute boundary, even if called exactly on one,
    and keeps waiting if sleep() returns early.
    """
    target = (int(time.time()) // 60 + 1) * 60
    while True:
        now = time.time()
        if now >= target:
            return now
        time.sleep(target - now)


# ---------------------------------------------------------------------------
# Is this computer's clock synced to network time?
# ---------------------------------------------------------------------------

SYNCED, NOT_SYNCED, UNKNOWN = "synced", "not synced", "unknown"


def windows_sync_status(output):
    """Interpret the output of `w32tm /query /status`. Returns (status, detail)."""
    if "0x80070426" in output:
        return NOT_SYNCED, "the Windows Time service isn't running"
    leap = re.search(r"Leap Indicator:\s*(\d)", output)
    source = re.search(r"Source:\s*(.+)", output)
    source = source.group(1).strip().split(",")[0] if source else "unknown"
    if not leap:
        return UNKNOWN, "couldn't understand the output of w32tm"
    if (leap.group(1) == "3" or "Local CMOS Clock" in source
            or "Free-running" in source):
        return NOT_SYNCED, f"Windows isn't syncing its clock to network time (source: {source})"
    return SYNCED, f"synced to {source}"


def linux_sync_status(output):
    """Interpret `timedatectl show --property=NTPSynchronized --value`."""
    value = output.strip().lower()
    if value == "yes":
        return SYNCED, "timedatectl reports the clock is synchronized"
    if value == "no":
        return NOT_SYNCED, "timedatectl reports the clock is not synchronized to network time"
    return UNKNOWN, "couldn't understand the output of timedatectl"


def clock_sync_status():
    """Return (status, detail), where status is SYNCED, NOT_SYNCED or UNKNOWN."""
    if sys.platform == "win32":
        command, interpret = ["w32tm", "/query", "/status"], windows_sync_status
    elif sys.platform.startswith("linux"):
        command = ["timedatectl", "show", "--property=NTPSynchronized", "--value"]
        interpret = linux_sync_status
    else:
        return UNKNOWN, f"there's no check for {sys.platform}"
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                errors="replace", timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return UNKNOWN, f"couldn't run {command[0]} ({e})"
    return interpret(result.stdout + result.stderr)


# ---------------------------------------------------------------------------
# Serial ports
# ---------------------------------------------------------------------------

PYSERIAL_MISSING = (
    "The pyserial package is not installed. Install it with:\n"
    "    pip install -r requirements.txt\n"
    "(see README.md for setting up a virtual environment).")


def import_pyserial():
    try:
        import serial
    except ImportError:
        raise RadioError(PYSERIAL_MISSING)
    return serial


def list_serial_ports():
    try:
        from serial.tools import list_ports
    except ImportError:
        raise RadioError(PYSERIAL_MISSING)
    return sorted(list_ports.comports(), key=lambda p: natural_key(p.device))


def natural_key(text):
    """Sort key that puts COM4 before COM10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


def normalize(text):
    """Uppercase letters and digits only, so "IC-7300", "ic7300" and "IC_7300" match."""
    return re.sub(r"[^A-Z0-9]", "", str(text).upper())


def port_text(port):
    fields = ("description", "manufacturer", "product", "serial_number", "hwid")
    return " ".join(str(getattr(port, f)) for f in fields if getattr(port, f, None))


def model_for_port(port):
    """Return the Model whose name appears in the port's USB details, or None."""
    text = normalize(port_text(port))
    matches = [m for m in MODELS if normalize(m.name) in text]
    return max(matches, key=lambda m: len(m.name)) if matches else None


def choose_port(ports, model):
    """Pick the radio's port: one naming the model, else one with an Icom-type USB chip.

    Returns (device, description of how it was chosen).
    """
    candidates = [p for p in ports if model_for_port(p) == model]
    how = f"its USB details name the {model.name}"
    if not candidates:
        candidates = [p for p in ports
                      if getattr(p, "vid", None) in USB_VENDOR_IDS and model_for_port(p) is None]
        if len(candidates) == 1:
            vendor = USB_VENDOR_IDS[candidates[0].vid]
            how = f"it's the only port with a {vendor} USB chip, as used in Icom radios"
    if len(candidates) == 1:
        return candidates[0].device, how
    if not candidates:
        raise RadioError(
            f"Couldn't find the {model.name}'s serial port. Check the USB cable and that the "
            "radio is on, run with --list-ports to see the ports, then choose one with --port.")
    names = ", ".join(p.device for p in candidates)
    raise RadioError(
        f"More than one port could be the {model.name} ({names}). "
        "Choose one with --port; --list-ports shows details.")


def open_port(serial, port, baud):
    """Open the radio's serial port with DTR and RTS turned off."""
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = baud
    ser.timeout = 1        # Seconds to wait for the radio's reply.
    ser.write_timeout = 1  # Seconds before giving up on a stuck write.
    # By default pyserial turns DTR and RTS on when it opens a port. Icom radios
    # can use DTR/RTS over USB for PTT or CW keying ("USB SEND" / "USB Keying"),
    # so turning them on could make the radio transmit. Keep them off.
    ser.dtr = False
    ser.rts = False
    ser.open()
    return ser


# ---------------------------------------------------------------------------
# Talking to the radio
# ---------------------------------------------------------------------------

def read_frame(ser, radio, max_frames=10):
    """Return the body of the next frame the radio sends us, or None on timeout.

    Skips other frames, such as our own command echoed back ("CI-V USB Echo
    Back" on) or broadcasts sent when "CI-V Transceive" is on.
    """
    for _ in range(max_frames):
        data = ser.read_until(bytes([END]))
        if not data.endswith(bytes([END])):
            return None  # Timed out waiting for the rest of a frame.
        start = data.rfind(PREAMBLE)
        if start < 0:
            continue
        frame = data[start + len(PREAMBLE):-1]  # destination, source, body
        if len(frame) >= 3 and frame[0] == CONTROLLER_ADDRESS and frame[1] == radio:
            return frame[2:]
    return None


def transaction(ser, radio, body):
    """Send one command (in a single write) and return the body of the radio's reply."""
    ser.reset_input_buffer()
    ser.write(build_frame(radio, body))
    ser.flush()
    return read_frame(ser, radio)


def check_ok(reply, what, model):
    if reply is None:
        raise TryAgain(f"no reply from the radio when setting the {what}")
    if reply == bytes([NG]):
        raise RadioError(
            f"the radio rejected the {what}. Check that the model setting "
            f"({model.name}) matches your radio.")
    if reply != bytes([OK]):
        raise TryAgain(f"unexpected reply when setting the {what}: {reply.hex(' ').upper()}")


def read_item(ser, radio, model, item, length, what):
    reply = transaction(ser, radio, query_body(item))
    if reply == bytes([NG]):
        raise RadioError(
            f"the radio wouldn't report its {what}. Check that the model setting "
            f"({model.name}) matches your radio.")
    values = parse_item_reply(reply, item, length)
    if values is None:
        raise TryAgain(f"no reply from the radio when reading its {what}")
    return values


def read_radio_clock(ser, radio, model):
    """Return ((year, month, day), (hour, minute)) from the radio."""
    hour, minute = read_item(ser, radio, model, model.time_item, 2, "time")
    century, year, month, day = read_item(ser, radio, model, model.date_item, 4, "date")
    return (century * 100 + year, month, day), (hour, minute)


def sync_once(ser, radio, model, offset_hours, set_date):
    """Wait for the next minute, set the radio's clock, and read it back.

    Returns the struct_time that was set.
    """
    now = wait_for_next_minute()
    t = radio_datetime(now, offset_hours)
    # The time goes first: it's the part that has to arrive right on the minute.
    check_ok(transaction(ser, radio, set_time_body(model, t.tm_hour, t.tm_min)), "time", model)
    if set_date:
        check_ok(transaction(ser, radio, set_date_body(model, t.tm_year, t.tm_mon, t.tm_mday)),
                 "date", model)

    date, hm = read_radio_clock(ser, radio, model)
    if hm != (t.tm_hour, t.tm_min):
        raise TryAgain(f"the radio accepted the time but reads back {hm[0]:02d}:{hm[1]:02d} "
                       f"instead of {t.tm_hour:02d}:{t.tm_min:02d}")
    if set_date and date != (t.tm_year, t.tm_mon, t.tm_mday):
        raise TryAgain(f"the radio accepted the date but reads back {format_date(date)} "
                       f"instead of {format_date((t.tm_year, t.tm_mon, t.tm_mday))}")
    return t


def format_date(ymd):
    return "{:04d}-{:02d}-{:02d}".format(*ymd)


NO_REPLY_HINT = (
    " Check the serial port, that the baud rate matches the radio's CI-V USB Baud Rate, "
    "and the model and CI-V address settings.")


def set_clock_with_retries(ser, radio, model, args, info):
    for attempt in range(args.retries + 1):
        try:
            return sync_once(ser, radio, model, args.offset, args.set_date)
        except TryAgain as e:
            if attempt == args.retries:
                raise RadioError(f"{e}.{NO_REPLY_HINT}")
            info(f"Problem: {e}. Trying again at the start of the next minute...")


# ---------------------------------------------------------------------------
# Settings: validation and parsing (shared by the defaults above, environment
# variables and command-line options)
# ---------------------------------------------------------------------------

def check_port(value):
    if not value:
        raise ValueError("serial port can't be empty")
    return value


def check_baud(value):
    if value not in BAUD_RATES:
        raise ValueError(f"baud rate must be one of {', '.join(map(str, BAUD_RATES))}, got {value}")
    return value


def check_offset(value):
    if value is not None and not MIN_OFFSET <= value <= MAX_OFFSET:
        raise ValueError(f"offset must be between {MIN_OFFSET} and +{MAX_OFFSET} hours, "
                         f"got {value:g}")
    return value


def check_address(value):
    if value is not None and not MIN_ADDRESS <= value <= MAX_ADDRESS:
        raise ValueError(f"CI-V address must be between {MIN_ADDRESS:02X} and "
                         f"{MAX_ADDRESS:02X} (hex), got {value:02X}")
    return value


def find_model(name):
    key = normalize(name)
    if key and not key.startswith("IC"):
        key = "IC" + key
    key = normalize(MODEL_ALIASES.get(key, key))
    for model in MODELS:
        if normalize(model.name) == key:
            return model
    raise ValueError(f"unknown model {name!r}; choose one of "
                     f"{', '.join(m.name for m in MODELS)}")


def check_model(value):
    return value if isinstance(value, Model) else find_model(value)


def parse_port(text):
    return check_port(text.strip())


def parse_baud(text):
    try:
        value = int(text)
    except ValueError:
        raise ValueError(f"baud rate must be a whole number, got {text!r}")
    return check_baud(value)


def parse_offset(text):
    """Parse hours to add to UTC; "local" (or "none") means the local time zone."""
    text = text.strip()
    if text.lower() in ("local", "none"):
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"offset must be a number of hours or 'local', got {text!r}")
    return check_offset(value)


def parse_address(text):
    """Parse a CI-V address written in hex: 94, 0x94 or 94h. "default" means the model's."""
    digits = text.strip().lower()
    if digits in ("default", "none"):
        return None
    if digits.endswith("h"):
        digits = digits[:-1]
    try:
        value = int(digits, 16)
    except ValueError:
        raise ValueError(f"CI-V address must be hexadecimal (e.g. 94 or 0x94), got {text!r}")
    return check_address(value)


def parse_model(text):
    return find_model(text)


def parse_retries(text):
    try:
        value = int(text)
    except ValueError:
        raise ValueError(f"retries must be a whole number, got {text!r}")
    if not 0 <= value <= 10:
        raise ValueError(f"retries must be between 0 and 10, got {value}")
    return value


def argparse_type(parse):
    """Adapt a parse_* function for argparse, so bad values give a clean usage error."""
    def convert(text):
        try:
            return parse(text)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e))
    convert.__name__ = parse.__name__.replace("parse_", "")
    return convert


# (setting name, default from the Settings section, environment variable, parser, checker)
SETTINGS = (
    ("port", lambda: serialport, ENV_PORT, parse_port, check_port),
    ("baud", lambda: baudrate, ENV_BAUD, parse_baud, check_baud),
    ("offset", lambda: gmtoffset, ENV_OFFSET, parse_offset, check_offset),
    ("address", lambda: radio_address, ENV_ADDRESS, parse_address, check_address),
    ("model", lambda: radio_model, ENV_MODEL, parse_model, check_model),
)


def resolve_defaults(parser, environ):
    """Return each setting's value from the environment, else the Settings section."""
    defaults = {}
    for name, default, env_var, parse, check in SETTINGS:
        text = environ.get(env_var, "")
        try:
            if text.strip():
                defaults[name] = parse(text)
            else:
                defaults[name] = check(default())
        except ValueError as e:
            where = (f"environment variable {env_var}" if text.strip()
                     else "Settings section of the script")
            parser.error(f"bad value in {where}: {e}")
    return defaults


def format_offset(value):
    return "local" if value is None else f"{value:g}"


def parse_args(argv, environ=None):
    """Parse the command line. Options override environment variables, which
    override the Settings section."""
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(
        description="Set an Icom radio's clock (date and time) from this computer's clock.",
        epilog="Defaults come from the environment variables "
               f"{ENV_PORT}, {ENV_BAUD}, {ENV_OFFSET}, {ENV_ADDRESS} and {ENV_MODEL} if they "
               "are set, otherwise from the Settings section of the script.")
    d = resolve_defaults(parser, environ)
    address = "model's default" if d["address"] is None else f"{d['address']:02X}"

    group = parser.add_argument_group("settings")
    group.add_argument("--port", type=argparse_type(parse_port), default=d["port"],
                       help=f"radio's serial port, or 'auto' to find it "
                            f"(default: {d['port']}; env {ENV_PORT})")
    group.add_argument("--baud", type=argparse_type(parse_baud), default=d["baud"],
                       help="must match the radio's CI-V USB Baud Rate "
                            f"(default: {d['baud']}; env {ENV_BAUD})")
    zone = group.add_mutually_exclusive_group()
    zone.add_argument("--offset", type=argparse_type(parse_offset), default=d["offset"],
                      metavar="HOURS",
                      help="hours to add to UTC for the radio's clock, or 'local' "
                           f"(default: {format_offset(d['offset'])}; env {ENV_OFFSET})")
    zone.add_argument("--local", dest="offset", action="store_const", const=None,
                      help="same as --offset local: use this computer's time zone")
    group.add_argument("--model", type=argparse_type(parse_model), default=d["model"],
                       help=f"radio model (default: {d['model'].name}; env {ENV_MODEL}; "
                            "see --list-models)")
    group.add_argument("--address", type=argparse_type(parse_address), default=d["address"],
                       metavar="HEX",
                       help=f"radio's CI-V address in hex (default: {address}; "
                            f"env {ENV_ADDRESS})")

    behaviour = parser.add_argument_group("behaviour")
    behaviour.add_argument("--no-date", dest="set_date", action="store_false",
                           help="set only the time, not the date")
    behaviour.add_argument("--no-clock-check", dest="clock_check", action="store_false",
                           help="don't check that this computer's clock is synced to "
                                "network time first")
    behaviour.add_argument("--retries", type=argparse_type(parse_retries), default=1,
                           help="extra attempts, one minute apart, if the radio doesn't "
                                "answer or the clock reads back wrong (default: %(default)s)")
    behaviour.add_argument("--quiet", action="store_true",
                           help="print only errors (handy for scheduled runs)")

    actions = parser.add_argument_group("other actions (instead of setting the clock)")
    action = actions.add_mutually_exclusive_group()
    action.add_argument("--show", action="store_true",
                        help="show the radio's date and time without changing them")
    action.add_argument("--dry-run", action="store_true",
                        help="print the commands for the current time without opening the port")
    action.add_argument("--list-ports", action="store_true",
                        help="list serial ports and which radio each looks like")
    action.add_argument("--list-models", action="store_true",
                        help="list supported radio models")
    return parser.parse_args(argv)


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------

def list_models():
    print("Supported models (default CI-V address):")
    for m in MODELS:
        print(f"  {m.name:<11} {m.address:02X}")
    print("Pass --model with one of these names. The IC-7851 entry also covers the IC-7850.")


def list_ports():
    ports = list_serial_ports()
    if not ports:
        print("No serial ports found.")
        return
    for p in ports:
        model = model_for_port(p)
        if model:
            looks = f"  <- looks like an {model.name}"
        elif getattr(p, "vid", None) in USB_VENDOR_IDS:
            looks = f"  <- {USB_VENDOR_IDS[p.vid]} USB chip, possibly an Icom radio"
        else:
            looks = ""
        print(f"{p.device}: {port_text(p)}{looks}")


def dry_run(model, radio, args):
    t = radio_datetime(time.time(), args.offset)
    print(f"Would set the {model.name} (CI-V address {radio:02X}) to "
          f"{time.strftime('%Y-%m-%d %H:%M', t)} ({describe_zone(args.offset)}) by sending:")
    print("  time: " + build_frame(radio, set_time_body(model, t.tm_hour, t.tm_min)).hex(" ").upper())
    if args.set_date:
        print("  date: " + build_frame(radio, set_date_body(
            model, t.tm_year, t.tm_mon, t.tm_mday)).hex(" ").upper())


def check_computer_clock(info):
    status, detail = clock_sync_status()
    if status == NOT_SYNCED:
        raise RadioError(
            f"this computer's clock doesn't seem to be synced to network time ({detail}), "
            "so the radio would be set to a wrong time. Fix the computer's time sync, or "
            "run with --no-clock-check to set the radio anyway.")
    if status == UNKNOWN:
        info(f"Note: couldn't check that this computer's clock is synced ({detail}).")


def show_clock(ser, radio, model, args):
    date, (hour, minute) = read_radio_clock(ser, radio, model)
    computer = radio_datetime(time.time(), args.offset)
    print(f"Radio:    {format_date(date)} {hour:02d}:{minute:02d}")
    print(f"Computer: {time.strftime('%Y-%m-%d %H:%M:%S', computer)} ({describe_zone(args.offset)})")


def main(argv=None, environ=None):
    args = parse_args(argv, environ)
    model = args.model
    radio = model.address if args.address is None else args.address

    def info(message):
        if not args.quiet:
            print(message)

    try:
        if args.list_models:
            list_models()
            return 0
        if args.list_ports:
            list_ports()
            return 0
        if args.dry_run:
            dry_run(model, radio, args)
            return 0

        if not args.show and args.clock_check:
            check_computer_clock(info)

        serial = import_pyserial()
        port = args.port
        if port.lower() == "auto":
            port, how = choose_port(list_serial_ports(), model)
            info(f"Using {port} for the {model.name}: {how}.")
        try:
            ser = open_port(serial, port, args.baud)
        except serial.SerialException as e:
            raise RadioError(
                f"Couldn't open serial port {port}: {e}. If another program (such as "
                "logging or digital-mode software) is using the port, close it and try again.")
        try:
            if args.show:
                try:
                    show_clock(ser, radio, model, args)
                except TryAgain as e:
                    raise RadioError(f"{e}.{NO_REPLY_HINT}")
                return 0
            info(f"Waiting for the start of the next minute to set the {model.name}...")
            t = set_clock_with_retries(ser, radio, model, args, info)
        except serial.SerialException as e:
            raise RadioError(f"Serial port error: {e}")
        finally:
            ser.close()
    except RadioError as e:
        message = str(e)
        print(f"Error: {message[0].upper()}{message[1:]}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelled.", file=sys.stderr)
        return 130

    what = "date and time" if args.set_date else "time"
    when = time.strftime("%Y-%m-%d %H:%M" if args.set_date else "%H:%M", t)
    info(f"Radio {what} set to {when} ({describe_zone(args.offset)}) and checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
