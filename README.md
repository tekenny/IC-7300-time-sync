# IC-7300-time-sync

Python 3 script that sets an Icom radio's clock (date and time) from your computer's clock over the radio's USB cable. It was written for the IC-7300 and also supports the IC-7300MK2, IC-705, IC-905, IC-9700, IC-7610, IC-7100 and IC-7850/7851.

Original script by Kevin Loughin, KB9RLW. There is a demo video on his YouTube channel: search YouTube for "KB9RLW python".

## What it does

An Icom radio's built-in clock drifts and has no way to set itself. This script copies your computer's date and time to it. If your computer's clock is synced to network time (NTP), as most are, the radio's clock ends up within a fraction of a second of the correct time.

Each time you run it, the script:

1. Checks that your computer's clock is synced to network time, so it doesn't copy a wrong time to the radio.
2. Finds the radio's USB serial port (or uses the one you give it) and opens it, keeping the DTR and RTS lines off so the radio can't be made to transmit (see [Transmit safety](#transmit-safety)).
3. Waits for the start of the next minute (up to 60 seconds).
4. Sends the radio the time, then the date. The radio is on UTC by default, or on another time zone if you choose.
5. Reads the radio's clock back to check it really changed. If the radio didn't answer or reads back wrong, it tries once more at the next minute.
6. Prints the result and exits.

You can also use it to [see the radio's current date and time](#seeing-the-radios-date-and-time) without changing anything.

### Why it waits for the next minute

Icom radios only let you set the hours and minutes, not the seconds. When the radio receives a new time, its seconds start again from 00. So the only way to get the radio accurate to within a fraction of a second is to send the time just as a new minute starts. Sent at, say, 40 seconds past the minute, the radio would be 40 seconds behind.

## Quick start

1. Connect the radio to your computer with a USB cable and turn it on.
2. Install Python 3 and pyserial (see [Setup](#setup)). If you set up the virtual environment described there, use `.venv\Scripts\python` (Windows) or `.venv/bin/python` (Linux/macOS) in place of `python` below.
3. Check that the script can see the radio:
   ```
   python Set_IC7300_time.py --list-ports
   ```
   The radio's port is marked, for example `COM9: Silicon Labs CP210x USB to UART Bridge (COM9) ... <- Silicon Labs USB chip, possibly an Icom radio`.
4. Set the clock:
   ```
   python Set_IC7300_time.py
   ```
   Output looks like:
   ```
   Using COM9 for the IC-7300: it's the only port with a Silicon Labs USB chip, as used in Icom radios.
   Waiting for the start of the next minute to set the IC-7300...
   Radio date and time set to 2026-12-06 14:27 (UTC) and checked.
   ```

For a radio other than the IC-7300, add `--model`, for example `--model IC-705`. If something goes wrong, the error message says what to check. [Radio settings](#radio-settings) covers the usual causes.

## Supported radios

| Model | Default CI-V address | `--model` value |
|---|---|---|
| IC-7300 | 94 | `IC-7300` (the default) |
| IC-7300MK2 | B6 | `IC-7300MK2` |
| IC-705 | A4 | `IC-705` |
| IC-905 | AC | `IC-905` |
| IC-9700 | A2 | `IC-9700` |
| IC-7610 | 98 | `IC-7610` |
| IC-7100 | 88 | `IC-7100` |
| IC-7850 / IC-7851 | 8E | `IC-7851` (or `IC-7850`) |

Model names can be written loosely: `IC-705`, `ic705` and `705` all work. `--list-models` prints this list.

The command numbers for each model come from [Hamlib](https://github.com/Hamlib/Hamlib), the radio-control library used by most ham radio software. The script has been checked against a simulated radio, not against every real model. Hamlib marks its IC-7300MK2 support as beta. If a model doesn't work, `--show` and the error messages will help show why.

Only Icom radios are supported. Some Yaesu and Kenwood radios can also have their clock set over CAT, but they use different commands.

## Setup

You need Python 3.9 or newer and the [pyserial](https://pypi.org/project/pyserial/) package. A virtual environment keeps pyserial separate from the rest of your system. Run these commands in the folder containing the script.

**Windows (PowerShell or Command Prompt)**
```
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

**Linux / macOS / Raspberry Pi**
```
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```
On Debian, Ubuntu and Raspberry Pi OS, install `python3-venv` first if the first command fails: `sudo apt install python3-venv`.

On Linux, your user also needs permission to use the serial port. Usually that means joining the `dialout` group (`sudo usermod -aG dialout $USER`), then logging out and back in.

You don't have to activate the virtual environment: running its Python directly, as above and below, is enough. If you'd rather not use one, `pip install pyserial` (or `sudo apt install python3-serial` on Debian-based systems) also works.

### Installing it as a command (optional)

The folder is also an installable Python package. Installing it gives you an `icom-time-sync` command that works from any folder and takes the same options as the script:
```
pipx install .                 # if you use pipx
python -m pip install .        # or into the current Python / virtual environment
icom-time-sync --show
```
The command uses a copy of the script made when you install it, so later edits to the script's Settings section don't affect it. Use environment variables or options for your settings instead, or reinstall after editing.

## Radio settings

On the IC-7300, these are under **MENU > SET > Connectors > CI-V**. The other models have the same settings in a similar menu.

- **CI-V USB Baud Rate** must match the script's baud rate (default 115200). This applies when **CI-V USB Port** is set to "Unlink from [REMOTE]". When it's set to "Link to [REMOTE]", the **CI-V Baud Rate** setting is used instead.
- **CI-V Address** must match the script's address. If you haven't changed it, the model's default (see [Supported radios](#supported-radios)) is used automatically.
- **CI-V USB Echo Back** and **CI-V Transceive** can be on or off.

### Transmit safety

Icom radios can use the USB serial port's DTR or RTS lines to key the transmitter (the **USB SEND** and **USB Keying (CW/RTTY)** settings). The script keeps DTR and RTS off when it opens the port, so it won't key the radio. On Linux the operating system can briefly turn these lines on as it opens the port, before the script can turn them off. If you use DTR/RTS keying with this radio, consider leaving those settings off while you use this script.

## Configuration

There are five settings. Each can be set in three places; later ones win:

1. The **Settings** section at the top of `Set_IC7300_time.py`
2. **Environment variables**
3. **Command-line options**

| Setting | Script variable | Environment variable | Option | Default |
|---|---|---|---|---|
| Serial port | `serialport` | `ICOM_PORT` | `--port` | `auto` |
| Baud rate | `baudrate` | `ICOM_BAUD` | `--baud` | `115200` |
| Time zone | `gmtoffset` | `ICOM_OFFSET` | `--offset HOURS` or `--local` | `0` (UTC) |
| Radio model | `radio_model` | `ICOM_MODEL` | `--model` | `IC-7300` |
| CI-V address | `radio_address` | `ICOM_ADDRESS` | `--address` | the model's default |

- **Serial port:** `auto` finds the radio by itself (see [Finding the radio's port](#finding-the-radios-port)). Or give a port such as `COM3` on Windows or `/dev/ttyUSB0` on Linux.
- **Baud rate:** one of 4800, 9600, 19200, 38400, 57600 or 115200.
- **Time zone:** hours to add to UTC. Keep it at 0 to run the radio on UTC, which most operators do. Fractions work (`5.5` for India). Use `local` (or `--local`) to follow your computer's own time zone, including daylight saving time changes. Your computer's time zone setting doesn't matter unless you choose `local`.
- **Radio model:** see [Supported radios](#supported-radios).
- **CI-V address:** only needed if you changed the radio's CI-V Address. Written in hex, as `94`, `0x94` or `94h`. `default` means the model's default.

A bad value in any of these stops the script with a message saying which setting is wrong and where it came from, before the port is opened. A bad environment variable is reported even if an option overrides it, so a broken setting doesn't go unnoticed.

`--help` lists every option and shows the defaults currently in effect, including any set by environment variables.

## Usage

```
python Set_IC7300_time.py [settings] [options]
```

Options that change how the clock is set:

| Option | What it does |
|---|---|
| `--no-date` | Set only the time, not the date. |
| `--no-clock-check` | Don't check that the computer's clock is synced first. |
| `--retries N` | Extra attempts, one minute apart, if the radio doesn't answer or reads back the wrong time. Default 1; 0 turns retrying off. A command the radio rejects isn't retried, since that usually means a wrong model setting. |
| `--quiet` | Print only errors. Handy for scheduled runs. |

Other things it can do instead of setting the clock:

| Option | What it does |
|---|---|
| `--show` | Show the radio's date and time next to the computer's, without changing anything. |
| `--dry-run` | Print the commands it would send for the current time, without opening the port. Doesn't need the radio or pyserial. |
| `--list-ports` | List serial ports and which ones look like a radio. |
| `--list-models` | List supported radio models. |

Examples:
```
python Set_IC7300_time.py --model IC-705              # a different radio
python Set_IC7300_time.py --port /dev/ttyUSB0         # a specific serial port
python Set_IC7300_time.py --offset -5                 # radio on UTC-5
python Set_IC7300_time.py --local                     # radio on this computer's time zone
python Set_IC7300_time.py --no-date --retries 0       # time only, single attempt
```

Using environment variables instead:
```
# Linux / macOS
ICOM_PORT=/dev/ttyUSB0 ICOM_MODEL=IC-9700 .venv/bin/python Set_IC7300_time.py

# Windows PowerShell
$env:ICOM_PORT = "COM3"
$env:ICOM_MODEL = "IC-705"
.venv\Scripts\python Set_IC7300_time.py
```

Exit codes:
- `0`: the clock was set and checked (or the other action succeeded).
- `1`: something went wrong. For example, the computer's clock isn't synced, the port couldn't be found or opened, or the radio didn't reply, rejected the command or read back the wrong time.
- `2`: a setting is invalid.
- `130`: cancelled with Ctrl+C.

### Seeing the radio's date and time

From the computer:
```
python Set_IC7300_time.py --show
```
```
Radio:    2026-12-06 14:27
Computer: 2026-12-06 14:27:12 (UTC)
```
The radio only reports hours and minutes, so a radio that's correct can look up to a minute behind the computer.

On the IC-7300 itself, the date and time are under **MENU > SET > Time Set > Date/Time**. The other models have a similar menu.

### Finding the radio's port

With the port set to `auto` (the default), the script looks at the USB details of each serial port:

1. A port whose USB details name the radio model is used. On Linux these usually include the model, for example `IC-7300 03001234`.
2. Otherwise, it uses the port with a Silicon Labs or Icom USB chip, as used in Icom radios. On Windows this is usually how the radio is found, because Windows doesn't show the model name.

If no port matches, or more than one does, the script stops and asks you to choose one with `--port`. `--list-ports` shows the details it looks at. Some radios, such as the IC-7610 and IC-9700, create two USB serial ports. For those, check the radio's manual for which port carries CI-V, and give it with `--port`.

Nothing else may be using the radio's serial port while the script runs, for example logging or digital-mode software. If something is, the script says it couldn't open the port.

### Checking the computer's clock

Before setting the radio, the script checks that the computer's clock is synced to network time:

- **Windows:** asks the Windows Time service (`w32tm /query /status`).
- **Linux:** asks systemd (`timedatectl`).
- **macOS and others:** there's no check. The script prints a note and continues.

If the clock isn't synced, the script stops without touching the radio. Fix the computer's time sync, or use `--no-clock-check` to set the radio anyway. If the check itself can't run, the script prints a note and continues.

## Running it automatically

Point the scheduler at the virtual environment's Python so pyserial is found, and add `--quiet` so it only produces output when something goes wrong. Adjust the paths to where you put the script.

**Linux cron**, every day at 03:00 (run `crontab -e`):
```
0 3 * * * /home/you/IC-7300-time-sync/.venv/bin/python /home/you/IC-7300-time-sync/Set_IC7300_time.py --quiet
```

**Windows Task Scheduler**: create a task whose action is
- Program: `C:\path\to\IC-7300-time-sync\.venv\Scripts\python.exe`
- Arguments: `Set_IC7300_time.py --quiet`
- Start in: `C:\path\to\IC-7300-time-sync`

If other software normally holds the radio's port, schedule the run for a time when it's closed.

## Running the tests

The tests use a simulated radio, clock and serial port, so no radio is needed. They cover setting the date and time, minute, hour, day and year rollovers, time zone offsets, the command details for every supported model, retries, reading back, finding the port, the clock check, and all settings.
```
# Windows
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -v

# Linux / macOS
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -v
```

On GitHub, the tests run automatically on every push and pull request, on Windows, Linux and macOS with Python 3.9 and 3.13 (see `.github/workflows/tests.yml`).

## Files

| File | What it is |
|---|---|
| `Set_IC7300_time.py` | The script. |
| `test_set_ic7300_time.py` | The tests. |
| `requirements.txt` | What the script needs (pyserial). |
| `requirements-dev.txt` | What the tests need (pyserial and pytest). |
| `pyproject.toml` | Package details, for installing it as the `icom-time-sync` command. |
| `.github/workflows/tests.yml` | Runs the tests on GitHub. |
