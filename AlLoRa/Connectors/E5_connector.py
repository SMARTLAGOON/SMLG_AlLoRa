"""Connector for a Wio-E5 AT modem: on a board over a UART, or on a computer over USB serial.

`open_port` picks the line from the connector config: a `port` key (a path such as
`/dev/cu.usbserial-1`) opens it with pyserial, otherwise `machine.UART` on `uart_id`, `tx`, `rx`.
"""
import re
from math import ceil

from AlLoRa.Connectors.Connector import Connector
from AlLoRa.utils.time_utils import current_time_ms, ticks_diff, sleep_ms
from AlLoRa.utils.debug_utils import print


class _Uart_port:
    """A board's UART. Built at the modem's power-on rate; `reconfigure` follows it to another."""

    def __init__(self, params, baudrate):
        from machine import UART
        self._params = params
        self._baudrate = baudrate
        self._timeout = params.get("timeout", 300)
        self._uart = UART(params.get("uart_id", 1), baudrate)
        self._init(txbuf=params.get("txbuf", 150), rxbuf=params.get("rxbuf", 150))

    def _init(self, **buffers):
        p = self._params
        self._uart.init(baudrate=self._baudrate, tx=p.get("tx", 43), rx=p.get("rx", 44),
                        bits=p.get("bits", 8), parity=p.get("parity", None),
                        stop=p.get("stop", 1), timeout=self._timeout, **buffers)

    def reconfigure(self, baudrate=None, timeout_ms=None):
        if baudrate is not None:
            self._baudrate = baudrate
        if timeout_ms is not None:
            self._timeout = timeout_ms
        self._init()

    def write(self, data):
        return self._uart.write(data)

    def any(self):
        return self._uart.any()

    def read(self, n=None):
        return self._uart.read(n) if n is not None else self._uart.read()


class _Pyserial_port:
    """A serial device on a computer, such as a USB-to-Grove cable. Never blocks on a read."""

    def __init__(self, params, baudrate):
        import serial
        self._serial = serial.Serial(params["port"], baudrate, timeout=0)

    def reconfigure(self, baudrate=None, timeout_ms=None):
        # pyserial applies a new rate to an open port. The connector polls, so it needs no
        # read timeout of its own.
        if baudrate is not None:
            self._serial.baudrate = baudrate

    def write(self, data):
        return self._serial.write(data)

    def any(self):
        return self._serial.in_waiting

    def read(self, n=None):
        n = self._serial.in_waiting if n is None else n
        if not n:
            return None
        return self._serial.read(n) or None


def _text(raw):
    # The modem speaks ASCII. A noise byte on the line is dropped rather than allowed to raise
    # inside a listen window and stop the node.
    try:
        return raw.decode()
    except ValueError:
        return bytes(b for b in raw if b < 128).decode()


def open_port(params, baudrate):
    if params.get("port"):
        return _Pyserial_port(params, baudrate)
    return _Uart_port(params, baudrate)


_open_port = open_port


class E5_connector(Connector):

    # The modem talks at 9600 after power-on (Seeed's AT specification, "UART"), and a new rate
    # takes effect only after a reset.
    POWER_ON_BAUDRATE = 9600
    # After AT+RESET the modem hears nothing for about a second, and a command sent then is
    # lost (firmware 4.0.11 on the bench: a fixed one-second wait lost the next two commands
    # every time). So the connector asks until it answers, giving up after this long.
    RESET_READY_MS = 5000
    READY_PROBE_MS = 200

    def __init__(self, open_port=None):
        super().__init__()
        self._open_port = open_port if open_port is not None else _open_port
        self.port = None
        self.rssi = None
        self.snr = None

    def config(self, config_json):
        if not config_json:
            super().config(config_json)
            return
        p = config_json
        self.debug = p.get("debug", True)
        self.baudrate = p.get("baudrate", 115200)
        self.tx_preamble = p.get("tx_preamble", 8)
        self.rx_preamble = p.get("rx_preamble", 8)
        self.crc = p.get("crc", "ON")
        self.iq = p.get("iq", "OFF")
        self.net = p.get("net", "ON")

        self.port = self._open_port(p, self.POWER_ON_BAUDRATE)
        self._command("AT+UART=BR,{}".format(self.baudrate), b"+UART: BR", 500)
        self._command("AT+RESET", b"+RESET", 1000)
        self.port.reconfigure(baudrate=self.baudrate)
        self._wait_until_up()
        self._command("AT+UART=TIMEOUT,0", b"+UART: TIMEOUT", 500)
        if not self._command("AT+MODE=TEST", b"+MODE: TEST", 2000)[0]:
            raise RuntimeError(
                "the E5 did not enter test mode at {} baud. Check the cable and that the modem "
                "is powered; a node that cannot reach its radio must not report ready.".format(
                    self.baudrate))
        self._read_mac()

        # The base class builds the codec, which matches replies against this node's address,
        # so the address has to be known first.
        super().config(p)
        self.debug = p.get("debug", True)
        if not self.set_rf_config(self.frequency, self.sf, self.bw, self.tx_power):
            raise RuntimeError(
                "the E5 refused the radio settings freq {}, SF{}, bandwidth {}, power {}. On its "
                "own defaults it would never hear its peer.".format(
                    self.frequency, self.sf, self.bw, self.tx_power))
        if self.debug:
            print("E5 ready: MAC {}, {} baud, freq {}, SF{}, BW {}, power {}".format(
                self.MAC, self.baudrate, self.frequency, self.sf, self.bw, self.tx_power))

    # --- talking to the modem ----------------------------------------------------------------

    def _wait_for(self, expected, timeout_ms, response=b""):
        start = current_time_ms()
        while ticks_diff(current_time_ms(), start) < timeout_ms:
            if self.port.any():
                chunk = self.port.read(self.port.any())
                if chunk:
                    response += chunk
                    if expected in response:
                        return True, response
            else:
                sleep_ms(1)
        return False, response

    def _wait_until_up(self):
        # A silent modem is not an error here: the test-mode command that follows is the one
        # that refuses to report ready.
        start = current_time_ms()
        while ticks_diff(current_time_ms(), start) < self.RESET_READY_MS:
            if self._command("AT", b"+AT: OK", self.READY_PROBE_MS)[0]:
                return

    def _command(self, cmd, expected, timeout_ms):
        self.port.write((cmd + "\r\n").encode())
        ok, response = self._wait_for(expected, timeout_ms)
        if self.debug:
            print("E5 {} -> {}".format(cmd, response))
        return ok, response

    def _read_mac(self):
        # The modem answers with DevAddr, DevEui and AppEui in that order. A frame carries an
        # 8-character address, so the node takes the last 8 hex digits of its DevEui, as the
        # other connectors take the last 8 of their WLAN MAC.
        ok, response = self._command("AT+ID", b"+ID: AppEui", 500)
        found = re.search(r"DevEui, ([0-9A-Fa-f:]+)", _text(response))
        if found:
            self.MAC = found.group(1).replace(":", "")[-8:].lower()
        elif self.debug:
            print("E5 gave no DevEui; keeping MAC", self.MAC)

    def set_rf_config(self, frequency, sf, bandwidth, tx_power):
        cmd = "AT+TEST=RFCFG,{},SF{},{},{},{},{},{},{},{}".format(
            frequency, sf, bandwidth, self.tx_preamble, self.rx_preamble, tx_power,
            self.crc, self.iq, self.net)
        ok, _ = self._command(cmd, b"+TEST: RFCFG", 2000)
        if ok:
            self.frequency = frequency
            self.sf = sf
            self.bw = bandwidth
            self.tx_power = tx_power
        return ok

    # --- Connector methods -------------------------------------------------------------------

    def transmit(self, wire):
        if len(wire) > Connector.MAX_LENGTH_MESSAGE:
            if self.debug:
                print("E5: frame of {} bytes is over the radio's limit".format(len(wire)))
            return False
        cmd = 'AT+TEST=TXLRPKT,"{}"'.format(wire.hex())
        # Wait for the air time plus the time the command takes on the serial line.
        line_ms = (len(cmd) + 2) * 10 * 1000 // self.baudrate
        air_ms = int(ceil(self.calculate_toa(self.sf, self.bw, self.cr, len(wire)) * 1200))
        self.port.write((cmd + "\r\n").encode())
        ok, response = self._wait_for(b"+TEST: TX DONE", air_ms + line_ms + 500)
        if self.debug:
            print("E5 sent {} bytes: {}".format(len(wire), ok))
        return ok

    def recv(self, focus_time=12):
        self.port.write(b"AT+TEST=RXLRPKT\r\n")
        ok, response = self._wait_for(b'"\r\n', int(focus_time * 1000))
        if not ok:
            return None
        text = _text(response)
        rssi = re.search(r"RSSI:(-?\d+)", text)
        snr = re.search(r"SNR:(-?\d+)", text)
        self.rssi = int(rssi.group(1)) if rssi else None
        self.snr = int(snr.group(1)) if snr else None
        packet = re.search(r'RX "([0-9A-Fa-f]*)"', text)
        if not packet:
            return None
        try:
            return bytes.fromhex(packet.group(1))
        except ValueError as e:
            if self.debug:
                print("E5: could not decode packet:", e)
            return None

    def get_rssi(self):
        return self.rssi

    def get_snr(self):
        return self.snr

    def change_rf_config(self, frequency=None, sf=None, bw=None, cr=None, tx_power=None,
                         backup=True):
        # One RFCFG carries every setting, so a change is one exchange with the modem.
        if backup:
            self.backup_rf_config()
        ok = self.set_rf_config(
            frequency if frequency is not None else self.frequency,
            sf if sf is not None else self.sf,
            bw if bw is not None else self.bw,
            tx_power if tx_power is not None else self.tx_power)
        if ok:
            self.update_timeouts()
            self.adaptive_timeout = self.max_timeout
            return True
        # A restore runs with backup=False; it must not restore again, or a silent modem
        # would recurse forever.
        if backup:
            self.restore_rf_config()
        return False

    def set_frequency(self, frequency):
        return self.set_rf_config(frequency, self.sf, self.bw, self.tx_power)

    def set_sf(self, sf):
        return self.set_rf_config(self.frequency, sf, self.bw, self.tx_power)

    def set_bw(self, bw):
        return self.set_rf_config(self.frequency, self.sf, bw, self.tx_power)

    def set_cr(self, cr):
        # The modem's test mode has no coding-rate setting.
        return False

    def set_transmission_power(self, tx_power):
        return self.set_rf_config(self.frequency, self.sf, self.bw, tx_power)
