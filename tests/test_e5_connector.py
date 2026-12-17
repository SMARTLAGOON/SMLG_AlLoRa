"""The E5 connector runs on a computer as well as on a board, and says what it means to the modem.

The Wio-E5 is an AT modem: the connector writes text commands and reads text replies, so the
same logic serves a UART on a Xiao and a USB serial cable on a laptop. Until now it imported
`machine.UART` and `utime` at the top, so it could only load on MicroPython, and nothing here
could run it at all. These tests drive it against a scripted modem whose replies follow Seeed's
"LoRa-E5 AT Command Specification" v1.0 (sections 4.3, 4.35 and 4.36, pages 52 to 55), the
document the module's firmware implements.

What they hold:

- **It loads and configures on CPython** through an injected port, in the order the modem needs:
  baud rate, reset (the new rate takes effect only after one), the port reopened at that rate,
  test mode, then the RF settings.
- **A single-setting change says what it means.** `set_sf`, `set_frequency`, `set_bw` and
  `set_transmission_power` passed `"SF7"` into a format that already writes `SF`, so the modem
  was told `SFSF7`, and `set_sf` ignored the value it was given.
- **Its address is eight hex characters, and the codec matches replies against it.** The E5
  reports a 16-digit DevEui; a v2 long-MAC header carries 8 bytes, and the codec was built
  before the connector had asked the modem at all, so it matched against `00000000`.
"""
import os
import sys
import types

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import AlLoRa.Connectors.E5_connector as e5_module  # noqa: E402
from AlLoRa.Connectors.E5_connector import E5_connector  # noqa: E402

DEVEUI = "2C:F7:F1:20:42:00:12:34"


class FakeE5Port:
    """A Wio-E5 in test mode, at the level of bytes on its serial line.

    Replies are the spec's, one line each, `\\r\\n` terminated. `air` holds packets waiting to be
    heard (bytes, rssi, snr); `sent` collects what the modem was asked to transmit.
    """

    def __init__(self, mute=False, deaf_after_reset=0):
        self.mute = mute
        # A real modem (firmware 4.0.11, bench 2026-12-17) hears nothing for about a second
        # after AT+RESET: the commands it is sent then are lost. Modelled as a count of lost
        # commands, since the tests do not wait in real time.
        self.deaf_after_reset = deaf_after_reset
        self._deaf = 0
        self.commands = []
        self.reconfigured = []
        self.sent = []
        self.air = []
        self._rx = bytearray()

    # --- the port contract the connector uses ------------------------------------------------
    def write(self, data):
        if isinstance(data, str):
            data = data.encode()
        for line in data.decode().split("\r\n"):
            if line:
                self.commands.append(line)
                if self._deaf:
                    self._deaf -= 1
                elif not self.mute:
                    self._answer(line)
        return len(data)

    def any(self):
        return len(self._rx)

    def read(self, n=None):
        if not self._rx:
            return None
        n = len(self._rx) if n is None else min(n, len(self._rx))
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def reconfigure(self, baudrate=None, timeout_ms=None):
        self.reconfigured.append((baudrate, timeout_ms))

    # --- the modem ---------------------------------------------------------------------------
    def _say(self, text):
        self._rx += (text + "\r\n").encode()

    def _answer(self, cmd):
        if cmd == "AT":
            self._say("+AT: OK")
        elif cmd.startswith("AT+UART=BR,"):
            # The reply as the real modem writes it (bench 2026-12-17), not "+UART=BR".
            self._say("+UART: BR, " + cmd.split(",", 1)[1].strip())
        elif cmd.startswith("AT+UART=TIMEOUT,"):
            self._say("+UART: TIMEOUT, " + cmd.split(",", 1)[1].strip())
        elif cmd == "AT+RESET":
            self._say("+RESET: OK")
            self._deaf = self.deaf_after_reset
        elif cmd == "AT+MODE=TEST":
            self._say("+MODE: TEST")
        elif cmd == "AT+ID":
            self._say("+ID: DevAddr, 42:00:12:34")
            self._say("+ID: DevEui, " + DEVEUI)
            self._say("+ID: AppEui, 80:00:00:00:00:00:00:06")
        elif cmd.startswith("AT+TEST=RFCFG,"):
            f, sf, bw = cmd.split(",", 1)[1].split(",")[:3]
            self._say("+TEST: RFCFG F:{}, {}, BW{}K, TXPR:8, RXPR:8, POW:14dBm, CRC:ON, "
                      "IQ:OFF, NET:ON".format(f, sf, bw))
        elif cmd.startswith("AT+TEST=TXLRPKT,"):
            hex_data = cmd.split(",", 1)[1].strip().strip('"')
            self.sent.append(bytes.fromhex(hex_data))
            self._say('+TEST: TXLRPKT "{}"'.format(hex_data.upper()))
            self._say("+TEST: TX DONE")
        elif cmd == "AT+TEST=RXLRPKT":
            self._say("+TEST: RXLRPKT")
            if self.air:
                payload, rssi, snr = self.air.pop(0)
                self._say("+TEST: LEN:{}, RSSI:{}, SNR:{}".format(len(payload), rssi, snr))
                self._say('+TEST: RX "{}"'.format(payload.hex().upper()))
        else:
            self._say("+AT: ERROR(-1)")

    def rfcfg_commands(self):
        return [c for c in self.commands if c.startswith("AT+TEST=RFCFG,")]


CONFIG = {
    "name": "X",
    "baudrate": 230400,
    "timeout": 190,
    "sf": 7,
    "freq": 868,
    "bandwidth": 125,
    "tx_power": 14,
    "min_timeout": 0.5,
    "max_timeout": 12,
    "debug": False,
}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    """The module's idle sleeps between polls would make every test slow."""
    monkeypatch.setattr(e5_module, "sleep_ms", lambda ms: None)


def _connector(port, **overrides):
    cfg = dict(CONFIG)
    cfg.update(overrides)
    c = E5_connector(open_port=lambda params, baudrate: port)
    c.config(cfg)
    return c


def test_it_configures_in_the_order_the_modem_needs():
    port = FakeE5Port()
    _connector(port)
    # A bare AT is only the connector asking whether the modem is up again after the reset.
    order = [c.split("=")[0] if "=" in c else c for c in port.commands if c != "AT"]
    assert order[:5] == ["AT+UART", "AT+RESET", "AT+UART", "AT+MODE", "AT+ID"]
    assert port.commands[0] == "AT+UART=BR,230400"
    # The new rate takes effect only after the reset, so the port follows it after the reset.
    assert port.reconfigured and port.reconfigured[0][0] == 230400
    assert port.rfcfg_commands()[-1] == "AT+TEST=RFCFG,868,SF7,125,8,8,14,ON,OFF,ON"


def test_its_address_is_eight_hex_characters_and_the_codec_uses_it():
    port = FakeE5Port()
    c = _connector(port)
    assert c.get_mac() == "42001234"
    # The codec matches a reply's destination against this node's own address.
    assert c.codec._my_mac == "42001234"


@pytest.mark.parametrize("setter,value,expected", [
    ("set_sf", 9, "AT+TEST=RFCFG,868,SF9,125,8,8,14,ON,OFF,ON"),
    ("set_frequency", 868.1, "AT+TEST=RFCFG,868.1,SF7,125,8,8,14,ON,OFF,ON"),
    ("set_bw", 250, "AT+TEST=RFCFG,868,SF7,250,8,8,14,ON,OFF,ON"),
    ("set_transmission_power", 10, "AT+TEST=RFCFG,868,SF7,125,8,8,10,ON,OFF,ON"),
])
def test_a_single_setting_change_tells_the_modem_that_setting(setter, value, expected):
    port = FakeE5Port()
    c = _connector(port)
    assert getattr(c, setter)(value) is True
    assert port.rfcfg_commands()[-1] == expected


def test_a_change_the_modem_refuses_returns_false_instead_of_recursing(monkeypatch):
    port = FakeE5Port()
    c = _connector(port)
    port.mute = True
    # Keep the silent waits short; each RFCFG waits up to two seconds for its answer.
    real_command = c._command
    monkeypatch.setattr(c, "_command", lambda cmd, exp, t: real_command(cmd, exp, 5))
    assert c.change_rf_config(sf=9) is False
    assert c.sf == 7


def test_transmit_sends_the_frame_as_hex_and_waits_for_tx_done():
    port = FakeE5Port()
    c = _connector(port)
    assert c.transmit(b"\x01\x02\xab") is True
    assert port.sent == [b"\x01\x02\xab"]


def test_transmit_reports_failure_when_the_modem_says_nothing():
    port = FakeE5Port()
    c = _connector(port)
    port.mute = True
    assert c.transmit(b"\x01") is False


def test_recv_returns_the_frame_with_its_rssi_and_snr():
    port = FakeE5Port()
    c = _connector(port)
    port.air.append((b"\xde\xad\xbe\xef", -71, 9))
    assert c.recv(focus_time=0.2) == b"\xde\xad\xbe\xef"
    assert c.get_rssi() == -71
    assert c.get_snr() == 9


def test_a_noise_byte_on_the_line_costs_the_frame_not_the_node():
    port = FakeE5Port()
    c = _connector(port)
    port.mute = True
    port._rx += b'+TEST: RXLRPKT\r\n\xff\xfe+TEST: LEN:2, RSSI:-50, SNR:9\r\n+TEST: RX "0102"\r\n'
    assert c.recv(focus_time=0.2) in (None, b"\x01\x02")


def test_a_modem_that_never_answers_stops_config_instead_of_looking_ready(monkeypatch):
    port = FakeE5Port(mute=True)
    real_wait = E5_connector._wait_for
    monkeypatch.setattr(E5_connector, "_wait_for",
                        lambda self, exp, t, response=b"": real_wait(self, exp, 5, response))
    with pytest.raises(RuntimeError, match="test mode"):
        _connector(port)


def test_a_modem_still_starting_after_its_reset_is_waited_for_not_talked_over():
    # On the bench a real E5 lost the two commands sent in the first second after AT+RESET,
    # so a node starting from the modem's power-on rate stopped with "did not enter test mode"
    # three times out of three, while the same modem answered every command a moment later.
    port = FakeE5Port(deaf_after_reset=3)
    _connector(port)
    after_reset = port.commands[port.commands.index("AT+RESET") + 1:]
    assert "AT+MODE=TEST" in after_reset
    assert after_reset.index("AT+UART=TIMEOUT,0") > 2  # sent only once the modem answered


def test_a_modem_that_refuses_the_radio_settings_stops_config(monkeypatch):
    port = FakeE5Port()
    answer = port._answer
    port._answer = lambda cmd: (port._say("+TEST: ERROR(-1)") if cmd.startswith(
        "AT+TEST=RFCFG,") else answer(cmd))
    real_wait = E5_connector._wait_for
    monkeypatch.setattr(E5_connector, "_wait_for",
                        lambda self, exp, t, response=b"": real_wait(self, exp, min(t, 50),
                                                                     response))
    with pytest.raises(RuntimeError, match="radio settings"):
        _connector(port)


def test_recv_returns_none_when_nothing_is_heard():
    port = FakeE5Port()
    c = _connector(port)
    assert c.recv(focus_time=0.05) is None


def test_the_program_every_node_runs_builds_an_edge_on_a_computer_with_an_e5(
        tmp_path, monkeypatch):
    """What the bench runs: a laptop, `examples/v3_hello/main.py`, and a config naming the E5's
    serial port. Only the cable is faked."""
    import importlib.util
    import json
    from AlLoRa.Nodes.Edge import Edge
    spec = importlib.util.spec_from_file_location(
        "v3_hello_main_e5", os.path.join(_ROOT, "examples", "v3_hello", "main.py"))
    generic = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generic)

    port = FakeE5Port()
    opened = []
    monkeypatch.setattr(e5_module, "_open_port",
                        lambda params, baudrate: opened.append(params["port"]) or port)
    config = {
        "name": "M", "node": "edge", "mesh_mode": False, "short_mac": True,
        "protocol_version": 3, "security_mode": "open", "session_id": 42, "debug": False,
        "queue_path": "Outbox",
        "connector": dict(CONFIG, driver="e5", port="/dev/cu.usbserial-1"),
    }
    (tmp_path / "AlLoRa.json").write_text(json.dumps(config))
    monkeypatch.chdir(tmp_path)
    node = generic.build_node(config, "AlLoRa.json", generic.build_connector("e5"))
    assert isinstance(node, Edge)
    assert opened == ["/dev/cu.usbserial-1"]
    assert node.connector.get_mac() == "42001234"


def test_a_computer_opens_the_named_serial_port_with_pyserial(monkeypatch):
    opened = []

    class FakeSerial:
        def __init__(self, path, baudrate, timeout=None):
            opened.append((path, baudrate))
            self.in_waiting = 0
            self.baudrate = baudrate
            self.timeout = timeout

    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=FakeSerial))
    port = e5_module.open_port({"port": "/dev/cu.usbserial-1"}, 9600)
    assert opened == [("/dev/cu.usbserial-1", 9600)]
    port.reconfigure(baudrate=230400)
    assert port._serial.baudrate == 230400
