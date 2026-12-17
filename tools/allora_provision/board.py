"""Talks to a T3S3 over USB, with the bench's known problems handled in code.

On native USB the port changes on every hard reset and `ampy` hangs. So file work uses
`mpremote`; a board running MicroPython enters download mode when asked, and one that does not is
reached through esptool's own reset. Only one program can hold a port. Commands go through an
injected `Runner`, so the tests need no board.
"""
import glob
import shutil
import subprocess
import time as _time

# The one file operation tool for these boards. `ampy` hangs on the USB-Serial/JTAG REPL.
MPREMOTE = "mpremote"

# `esptool` has shipped under both names across its versions, and a machine may have either.
# Resolved rather than insisted on, so a working install is not rejected over its filename.
ESPTOOL_NAMES = ("esptool.py", "esptool")
ESPTOOL = ESPTOOL_NAMES[0]


def resolve_esptool(which=None):
    """Whichever name esptool answers to here, or the canonical one to complain about."""
    which = which or shutil.which
    for name in ESPTOOL_NAMES:
        if which(name):
            return name
    return ESPTOOL

CHIP = "esp32s3"

# Where a T3S3 shows up. macOS names native-USB CDC devices `cu.usbmodem*`; the Linux names are
# here so the wizard is not a mac-only tool, and other USB serial devices (a phone, another dev
# board) can match these too, which is exactly why a candidate is probed and never assumed.
PORT_GLOBS = ("/dev/cu.usbmodem*", "/dev/ttyACM*", "/dev/ttyUSB*")

_PROBE_TOKEN = "ALLORA_PROBE"

# How long a probe waits for a REPL that may not be there. Generous, because it is the
# ceiling on a healthy board answering slowly, not a budget for a dead one.
PROBE_TIMEOUT = 15

# The same value the node itself reports: `Node.MAC` is the last 8 hex characters of the WLAN
# interface's address, and on these boards that is what tells two identical T3S3s apart before
# either has an identity. Best-effort, because a board whose connector takes its address from
# somewhere else (a LoPy4, an E5) has no WLAN to ask.
_MAC_SNIPPET = (
    "try:\n"
    "    import ubinascii, network\n"
    "    w = network.WLAN(network.STA_IF); w.active(True)\n"
    "    print('MAC:' + ubinascii.hexlify(w.config('mac')).decode()[-8:])\n"
    "    w.active(False)\n"
    "except Exception as e:\n"
    "    print('MAC:unknown')\n"
)

# Asks the board for its identity through the library's own code, creating the key on the spot
# if the board has none. Deriving it this way rather than reading a boot banner off the serial
# line avoids the race the native-USB port makes unavoidable: the banner is printed while the
# port is still re-enumerating, so it is routinely missed. It is also the same call the node
# itself makes, so the fingerprint is the one the node will use, not a second opinion about it.
_IDENTITY_SNIPPET = (
    "from AlLoRa.Protocol.Security.identity import load_or_create_identity\n"
    "from os import urandom\n"
    "print('DEVID:' + load_or_create_identity({path!r}, urandom)[2].hex())\n"
)


# Asks the library its version. The library is frozen into the firmware, so this is the question
# "will the program we are about to push boot on this build". Builds made before the 3.0.0
# release carry no version, and their Edge takes no data_source=, which the program passes.
_LAYOUT_SNIPPET = (
    "from AlLoRa import __version__\n"
    "print('ALLORA_VERSION:' + __version__)\n"
)
# Raise this, and AlLoRa.__version__, whenever examples/v3_hello/main.py starts using a name an
# older library lacks, along with the version refuse_an_older_library names in steps.py: the
# wizard installs that program onto whatever firmware the board carries, so boards need a rebuild.
_OLDEST_LIBRARY = (3, 0, 0)


class BoardError(RuntimeError):
    """Something the board or a tool said no to, phrased for whoever is at the bench."""


class Runner:
    """Runs an external command. The one place this package touches the outside world."""

    def run(self, argv, timeout=120, capture=True):
        try:
            completed = subprocess.run(
                argv, timeout=timeout,
                stdout=subprocess.PIPE if capture else None,
                stderr=subprocess.PIPE if capture else None)
        except FileNotFoundError:
            raise BoardError(
                "{} is not on PATH. The wizard shells out to `mpremote` and `esptool`, which "
                "are deliberately not part of the AlLoRa install. Run `provision doctor` and "
                "it will tell you exactly how to get them, or `provision doctor --install` and "
                "it will do it.".format(argv[0]))
        except subprocess.TimeoutExpired:
            raise BoardError(
                "{} did not finish within {}s. On these boards that usually means something "
                "else is holding the port: close any capture, `mpremote` or `screen` on "
                "it.".format(argv[0], timeout))
        out = (completed.stdout or b"").decode("utf-8", "replace")
        err = (completed.stderr or b"").decode("utf-8", "replace")
        return completed.returncode, out, err


def candidate_ports(globs=PORT_GLOBS):
    """Every serial device that could be a board. Not every one of them is.

    Other USB serial devices can be present and they are not T3S3s, so this is the start of
    discovery and never the end of it: a candidate becomes a board only once it answers.
    """
    found = []
    for pattern in globs:
        found.extend(glob.glob(pattern))
    return sorted(set(found))


def discover_boards(runner=None, globs=PORT_GLOBS):
    """The candidate ports that answer a MicroPython REPL, in discovery order."""
    runner = runner or Runner()
    return [port for port in candidate_ports(globs) if Board(port, runner=runner).alive()]


def _short_mac(text):
    """The last 8 hex digits of the `MAC: aa:bb:cc:dd:ee:ff` line esptool prints, or None.

    The same 8 digits `mac()` reads from MicroPython: on these boards the WiFi station address
    is the chip's base address, so a board is named the same before and after its first flash
    (9eeff0ac on the bench, 2026-12-09, both ways).
    """
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("MAC:"):
            digits = "".join(c for c in line[len("MAC:"):].lower() if c in "0123456789abcdef")
            if len(digits) == 12:
                return digits[-8:]
    return None


class Board:
    """One board, addressed by the port it is currently answering on."""

    def __init__(self, port, runner=None, mpremote=MPREMOTE, esptool=None, sleep=None,
                 which=None):
        self.port = port
        self.runner = runner or Runner()
        self.mpremote = mpremote
        self.esptool = esptool or resolve_esptool(which)
        self._sleep = sleep or _time.sleep

    # --- the REPL -----------------------------------------------------------------------

    def _mpremote(self, args, timeout=60):
        return self.runner.run([self.mpremote, "connect", self.port] + list(args),
                               timeout=timeout)

    def alive(self, timeout=PROBE_TIMEOUT):
        """Whether a MicroPython REPL answers on this port right now.

        The timeout is the cost of a *negative* answer and nothing else: a board that is there
        replies in a second or two, while a port that enumerates and answers nothing blocks
        `mpremote` for the whole of it. That is why the post-flash wait passes a shorter one --
        it asks this question repeatedly of a port that is silent by definition.
        """
        try:
            code, out, _ = self._mpremote(["exec", "print('{}')".format(_PROBE_TOKEN)],
                                          timeout=timeout)
        except BoardError:
            return False
        return code == 0 and _PROBE_TOKEN in out

    def exec(self, code, timeout=60):
        """Run a snippet on the board and return its stdout.

        This interrupts whatever the board was running, which is deliberate and is how a
        provisioned node is questioned: `main.py` is a loop that never returns, so waiting for
        it politely would wait forever.
        """
        returncode, out, err = self._mpremote(["exec", code], timeout=timeout)
        if returncode != 0:
            raise BoardError("the board at {} refused a command: {}".format(
                self.port, (err or out).strip()))
        return out

    def mac(self):
        """The board's short MAC, or None if it could not be asked.

        Discovery answers "is something there"; this answers "which board is it". Two T3S3s on a
        desk are indistinguishable until one of them says a number, and the operator needs that
        before deciding which one is the Edge.
        """
        try:
            out = self.exec(_MAC_SNIPPET, timeout=30)
        except BoardError:
            return None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("MAC:"):
                value = line[len("MAC:"):].strip()
                return None if value == "unknown" else value
        return None

    def wait_for_repl(self, attempts=10, delay=1.0, probe_timeout=PROBE_TIMEOUT,
                      on_attempt=None):
        """Poll until the REPL answers, or give up.

        Needed after a flash: the write ends in a hard reset, the native-USB port
        re-enumerates, and `mpremote` reports `could not enter raw repl` until the board has
        come back. On a board that stays silent the caller escalates: a reset over the wire
        first, and only then a finger on RESET.

        `on_attempt(number, attempts)` is called before each probe. A caller that has a person
        watching passes one, because the cost of this wait is measured in minutes and a
        terminal that prints nothing for two of them is indistinguishable from a hang.
        """
        for attempt in range(attempts):
            if on_attempt is not None:
                on_attempt(attempt + 1, attempts)
            if self.alive(timeout=probe_timeout):
                return True
            if attempt < attempts - 1:
                self._sleep(delay)
        return False

    def wake(self, timeout=60, settle=5):
        """Hard-reset the board over the wire, for when the flash's own reset did not take.

        `flash()` already ends its write with `--after hard_reset`, and on this hardware the
        board still comes back silent: enumerated, answering no REPL, sitting below
        MicroPython. A second, separate `esptool` call issues a reset the board does act on,
        which is what makes the tap on RESET avoidable rather than routine. Measured on the
        bench on 2026-08-27: the board never returned by itself, and this recovered it every
        time it was tried.

        The settle matters as much as the call. The reset lands, the native-USB port
        re-enumerates, and a probe fired immediately reads as a failure on a board that is
        about to be fine.

        Only ever called against a port that answers nothing: this puts a board into the ROM
        loader, so aiming it at a healthy board would take it down rather than bring it back.
        """
        returncode, _, _ = self.runner.run(
            [self.esptool, "--port", self.port, "--after", "hard_reset", "chip_id"],
            timeout=timeout)
        self._sleep(settle)
        return returncode == 0

    # --- files --------------------------------------------------------------------------

    # What `mpremote fs cat` says when the file genuinely is not there, as opposed to when the
    # read failed for some other reason. The difference matters more than it looks: a read that
    # failed because the port was busy, and was reported as "no such file", makes a board that
    # holds an identity look like a fresh one, and the next step erases it.
    _ABSENT_MARKERS = ("enoent", "no such file", "errno 2")

    def read_remote(self, name, timeout=60):
        """The contents of a file on the board, or None if the board has no such file.

        Raises rather than returning None when the read failed for any other reason. A caller
        cannot act on "None" if None means both "there is nothing here" and "I could not
        look".
        """
        returncode, out, err = self._mpremote(["fs", "cat", name], timeout=timeout)
        if returncode == 0:
            return out
        message = (err or out).strip()
        if any(marker in message.lower() for marker in self._ABSENT_MARKERS):
            return None
        raise BoardError(
            "could not read {} from the board at {}: {}".format(name, self.port, message))

    def write_remote(self, local_path, name, timeout=120):
        returncode, out, err = self._mpremote(
            ["fs", "cp", local_path, ":" + name], timeout=timeout)
        if returncode != 0:
            raise BoardError("could not write {} to the board at {}: {}".format(
                name, self.port, (err or out).strip()))
        return name

    def mkdir_remote(self, name, timeout=60):
        """Make a directory on the board, treating "it is already there" as success.

        `mpremote fs mkdir` fails on an existing directory, and re-provisioning a board that
        already has its outbound folder is the ordinary case rather than an error. Nothing else
        distinguishes the two outcomes, so the caller is told it worked either way and finds out
        for real when the file it wanted to put there is written.
        """
        self._mpremote(["fs", "mkdir", name], timeout=timeout)
        return name

    def remove_remote(self, name, timeout=60):
        returncode, _, _ = self._mpremote(["fs", "rm", name], timeout=timeout)
        return returncode == 0

    # --- identity -----------------------------------------------------------------------

    def identity_material(self, path="identity.key"):
        """The board's stored identity scalar, or None if it has never made one.

        Raises if the board could not be asked, which is the whole point of asking: the caller
        is about to erase this file.
        """
        raw = self.read_remote(path)
        if raw is None:
            return None
        material = raw.strip()
        return material or None

    def ensure_identity(self, path="identity.key", timeout=120):
        """The board's `device_id`, as hex, generating and persisting the key if it has none.

        The key is made *on the board* and never on the laptop. That is what makes a
        `device_id` something the board proves it holds rather than something an operator
        assigned it, and a wizard that minted these on the host would invent a flow the
        library does not have.
        """
        out = self.exec(_IDENTITY_SNIPPET.format(path=path), timeout=timeout)
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("DEVID:"):
                return line[len("DEVID:"):].strip()
        raise BoardError(
            "the board at {} did not report a device_id. That usually means the firmware "
            "predates the secure path: AlLoRa is frozen into the image, so a library change "
            "only reaches the board through a fresh build.".format(self.port))

    def has_current_library(self, timeout=60):
        """Whether the AlLoRa this board carries is at least the release the pushed program needs."""
        try:
            out = self.exec(_LAYOUT_SNIPPET, timeout=timeout)
        except BoardError as e:
            # Only a failed import says the library is old. Anything else, such as a busy port,
            # is passed on as it is: reflashing would not fix it.
            if "ImportError" in str(e):
                return False
            raise
        for line in out.splitlines():
            if line.strip().startswith("ALLORA_VERSION:"):
                parts = line.strip()[len("ALLORA_VERSION:"):].split(".")
                try:
                    return tuple(int(p) for p in parts) >= _OLDEST_LIBRARY
                except ValueError:
                    return False
        return False

    # --- flashing -----------------------------------------------------------------------

    def loader_mac(self, timeout=60, settle=3):
        """The board's short MAC as its ROM loader reports it, or None if the loader is silent.

        This is how a board that runs no MicroPython is found and named: esptool's own reset
        reaches the loader over native USB with no button pressed (the bench, 2026-12-09, on a
        T3S3 carrying another program and again fully erased). The board is reset back into
        whatever it runs afterwards.

        Asked twice before giving up: one esptool session in five that day failed with
        pySerial's "Device not configured" and the next, three seconds later, worked. Only for
        a port that answered no REPL, since it resets the board under whatever it was doing.
        """
        argv = [self.esptool, "--chip", CHIP, "--port", self.port,
                "--before", "default_reset", "--after", "hard_reset", "chip_id"]
        for attempt in range(2):
            try:
                returncode, out, _ = self.runner.run(argv, timeout=timeout)
            except BoardError:
                returncode, out = 1, ""
            mac = _short_mac(out) if returncode == 0 else None
            if mac:
                return mac
            if attempt == 0:
                self._sleep(settle)
        return None

    def enter_bootloader(self, timeout=30):
        """Put a board running MicroPython in download mode, so a flash needs nobody at the bench.

        Asked of MicroPython rather than left to esptool's reset, because this board is running
        a program and MicroPython stops it cleanly. esptool's reset does reach the loader over
        native USB too: it is how a board with no MicroPython is flashed (`loader_mac`). Holding
        BOOT is left for a port that answers neither.
        """
        returncode, out, err = self._mpremote(
            ["exec", "import machine; machine.bootloader()"], timeout=timeout)
        # The board vanishes mid-command by design: it reboots into the ROM loader and the
        # port re-enumerates under it, so mpremote frequently reports failure on a call that
        # did exactly what it was asked. The result is decided by whether the loader answers,
        # not by this return code.
        self._sleep(2)
        return returncode == 0

    def flash(self, bin_path, timeout=600):
        """Erase and write the firmware, keeping the board in the loader in between.

        The two commands are chained so the board stays in the loader between them, with no
        reboot into an erased flash in the middle: the erase is told not to reset afterwards,
        and the write is told the board is already in the loader and to hard-reset out of it
        at the end.

        The erase starts with esptool's own reset into the loader, which was always its
        default and is spelled out because a board running no MicroPython depends on it:
        nothing else has put that board in the loader.
        """
        erase = [self.esptool, "--chip", CHIP, "--port", self.port,
                 "--before", "default_reset", "--after", "no_reset", "erase_flash"]
        write = [self.esptool, "--chip", CHIP, "--port", self.port,
                 "--before", "no_reset", "--after", "hard_reset",
                 "write_flash", "-z", "0x0", bin_path]
        for argv in (erase, write):
            returncode, out, err = self.runner.run(argv, timeout=timeout)
            if returncode != 0:
                raise BoardError(
                    "{} failed on {}: {}\nIf the board is not in download mode, hold BOOT, tap "
                    "RESET, release BOOT, and run this again.".format(
                        argv[-1] if argv is erase else "write_flash", self.port,
                        (err or out).strip()))
        return True

    # --- running ------------------------------------------------------------------------

    def start_program(self, timeout=30):
        """Hard-reset the board so it boots into `main.py` and is left running it.

        The last thing a command does to a board. A soft reset issued through `mpremote exec`
        comes back to the REPL without running `main.py`, because it is issued from mpremote's
        raw REPL, and every later `mpremote` call stops whatever is running. Checked on a T3-S3 on 2026-10-20: the
        port keeps its name across this reset. Nothing is asked of the board afterwards,
        because asking would stop the program again.

        False rather than an exception when it does not take, a timeout included: by now the
        board's files are written, so a reset that failed is a tap on RESET, and the boards
        after this one still have to be started.
        """
        try:
            code, _, _ = self._mpremote(["reset"], timeout=timeout)
        except BoardError:
            return False
        return code == 0

    def run_script(self, local_path, timeout=300):
        """Run a local script on the board and return everything it printed.

        `mpremote run` soft-resets, which does *not* re-enumerate the port, so its output is
        caught from the script's first `print`. A capture attached to the serial device cannot
        do that: the port drops on a hard reset and comes back under a new name, and the
        capture is left holding a device that no longer exists.
        """
        returncode, out, err = self.runner.run(
            [self.mpremote, "connect", self.port, "run", local_path], timeout=timeout)
        return returncode, out, err
