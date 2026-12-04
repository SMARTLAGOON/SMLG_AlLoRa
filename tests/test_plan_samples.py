"""One set of sample plans, judged the same way by the toolkit and by the control site.

The control site writes plans and the toolkit runs them, and each side checks a plan with its own
code. Two checkers drift: a key one side accepts and the other drops is a setting that reaches
the website's preview and never the board. `plan_samples/cases.json` is the contract between
them. The site keeps a byte-identical copy and runs its own check over it; this file runs
`plan.validate` over the same cases.

The cases cover what a plan may say since the site started drawing deployments: an Edge's own
radio setting, the boundary blocks, and a node that runs on a computer through an adapter board.
"""
import copy
import json
import os
import re

import pytest

from tools.allora_provision import plan as plan_module

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)

with open(os.path.join(_HERE, "plan_samples", "cases.json")) as _f:
    _CASES = json.load(_f)["cases"]


# The words that show the toolkit refused each case for that case's own flaw. A refused case
# passes just as well when some other check stops it first, which would hide a missing check.
_REFUSED_FOR = {
    "an entry key nobody knows": "'colour'",
    "an rf on the Hub's entry": "the hub carries an rf",
    "an Edge's rf that leaves out the bandwidth": "leaves out bandwidth",
    "spreading factor 13": "sf 13",
    "a default rf whose frequency is not a number": "the plan's rf says freq",
    "a data_source on the Hub": "the hub carries a data_source",
    "a data_sink on an Edge": "edge 1 carries a data_sink",
    "a sink kind the node program does not build": "'kafka'",
    "a sink key its kind does not take": "'hosts'",
    "a bandwidth of 62.5 kHz": "says bandwidth 62.5, and a plan runs 125, 250, 500 kHz",
    "an rf block with a key it does not hold": "names cr, and holds only sf, freq, bandwidth",
    "a secret in a sink": "holds a token",
    "the result path inside the sink": "'result_path' inside the block",
    "an http sink with no url": "names no url",
    "a computer with a radio and an adapter": "both a radio and an adapter",
    "a computer with neither a radio nor an adapter": "names no adapter",
    "a computer bound by a MAC": "bound by host, and names a MAC",
    "a flashed board bound by a host": "a flashed board, and names a host",
    "a computer with a firmware image": "Leave firmware out",
    "an adapter on a flashed board": "carries its own radio, and names an adapter",
    "an adapter that is itself a computer": "adapter is a computer",
    "an adapter whose board cannot carry its radio": "does not carry an lopy4",
    "a link the library has no adapter for": "link \"bluetooth\"",
    "a Wi-Fi setting on a serial link": "names ssid, which a serial link does not take",
    "a Wi-Fi password in the plan": "holds psw",
}


@pytest.mark.parametrize("case", _CASES, ids=[c["name"] for c in _CASES])
def test_the_toolkit_judges_each_sample_plan_as_the_contract_says(case):
    if case["verdict"] == "accept":
        plan_module.validate(case["plan"])
    else:
        with pytest.raises(ValueError) as raised:
            plan_module.validate(case["plan"])
        assert _REFUSED_FOR[case["name"]] in str(raised.value)


def test_every_case_has_a_unique_name_a_verdict_and_a_reason():
    """The names key `_REFUSED_FOR`, which is what shows each refused case is stopped by its
    own flaw rather than by some other check."""
    names = [c["name"] for c in _CASES]
    assert len(names) == len(set(names)), "two cases share a name"
    for case in _CASES:
        assert case["verdict"] in ("accept", "refuse"), case["name"]
        assert case["why"].strip(), case["name"]


def test_an_unknown_entry_key_is_refused_and_named():
    """Dropped would be worse than refused: the board would come up without the setting."""
    case = next(c for c in _CASES if c["name"] == "an entry key nobody knows")
    with pytest.raises(ValueError) as raised:
        plan_module.validate(case["plan"])
    assert "colour" in str(raised.value)


def test_a_refused_secret_is_named_by_its_key_and_never_its_value():
    case = next(c for c in _CASES if c["name"] == "a Wi-Fi password in the plan")
    with pytest.raises(ValueError) as raised:
        plan_module.validate(case["plan"])
    assert "psw" in str(raised.value)
    assert "hunter2" not in str(raised.value)


def test_building_a_plan_keeps_the_keys_an_entry_carries():
    """`build` used to copy five keys and drop the rest, which is how an Edge's own rf vanished."""
    far = {"mac": "aa", "name": "far", "board": "t3s3", "radio": "sx127x", "firmware": None,
           "rf": {"sf": 11, "freq": 868, "bandwidth": 125},
           "data_source": {"kind": "disk"}}
    hub = {"host": None, "name": "G", "board": "computer", "firmware": None,
           "adapter": {"mac": None, "board": "t3s3", "radio": "sx127x", "firmware": None,
                       "link": "usb"}}
    doc = plan_module.build("scratch", "f", "secure", {"sf": 7, "freq": 868, "bandwidth": 125},
                            [far], hub)
    assert doc["edges"][0]["rf"] == far["rf"]
    assert doc["edges"][0]["data_source"] == {"kind": "disk"}
    assert doc["hub"]["adapter"]["link"] == "usb"
    assert "radio" not in doc["hub"], "a computer's radio is its adapter's"
    plan_module.validate(doc)


def test_a_hosted_entry_counts_as_bound_by_its_host():
    hub = {"host": "rakpios.local", "name": "G", "board": "computer", "firmware": None,
           "adapter": {"mac": None, "board": "t3s3", "radio": "sx127x", "firmware": None,
                       "link": "usb"}}
    edge = {"mac": "aa", "name": "S", "board": "t3s3", "radio": "sx127x", "firmware": None}
    doc = plan_module.build("scratch", "f", "secure", {"sf": 7, "freq": 868, "bandwidth": 125},
                            [edge], hub)
    assert plan_module.unbound(doc) == []


def _bench_plan():
    return copy.deepcopy(next(c for c in _CASES if c["name"] == "the bench pair")["plan"])


def _computer(host, adapter_mac=None):
    return {"host": host, "name": "G", "board": "computer", "firmware": None,
            "adapter": {"mac": adapter_mac, "board": "t3s3", "radio": "sx127x",
                        "firmware": None, "link": "usb"}}


def test_an_entry_with_a_host_and_no_board_is_refused_not_a_crash():
    doc = _bench_plan()
    del doc["hub"]["board"]
    doc["hub"]["host"] = "x"
    with pytest.raises(ValueError) as raised:
        plan_module.validate(doc)
    assert "names no board" in str(raised.value)


def test_a_boundary_kind_that_is_not_a_word_is_refused_not_a_crash():
    doc = _bench_plan()
    doc["edges"][0]["data_source"] = {"kind": ["disk"]}
    with pytest.raises(ValueError) as raised:
        plan_module.validate(doc)
    assert "kind" in str(raised.value)


def test_an_adapter_cannot_be_the_board_an_edge_already_is():
    """One board is one node, and an adapter is a board."""
    doc = _bench_plan()
    doc["hub"] = _computer(None, adapter_mac=doc["edges"][0]["mac"])
    with pytest.raises(ValueError) as raised:
        plan_module.validate(doc)
    assert "named twice" in str(raised.value)


@pytest.mark.parametrize("link", [["usb"], {"kind": "usb"}])
def test_an_adapter_link_that_is_not_a_name_is_refused_not_a_crash(link):
    doc = _bench_plan()
    doc["hub"] = _computer("pi.local")
    doc["hub"]["adapter"]["link"] = link
    with pytest.raises(ValueError, match="names link"):
        plan_module.validate(doc)


def test_two_nodes_on_one_computer_are_refused():
    doc = _bench_plan()
    doc["hub"] = _computer("pi.local")
    edge = _computer("pi.local")
    edge["name"] = "S"
    doc["edges"] = [edge]
    with pytest.raises(ValueError) as raised:
        plan_module.validate(doc)
    assert "pi.local" in str(raised.value)


def test_a_host_that_is_not_a_name_is_refused_not_a_crash():
    doc = _bench_plan()
    doc["hub"] = _computer(["x"])
    edge = _computer(["x"])
    edge["name"] = "S"
    doc["edges"] = [edge]
    with pytest.raises(ValueError) as raised:
        plan_module.validate(doc)
    assert "host" in str(raised.value)


def test_a_host_name_is_compared_without_its_case():
    doc = _bench_plan()
    doc["hub"] = _computer("Pi.local")
    edge = _computer("pi.local")
    edge["name"] = "S"
    doc["edges"] = [edge]
    with pytest.raises(ValueError) as raised:
        plan_module.validate(doc)
    assert "run on" in str(raised.value)


def _adapter_reads(name):
    """The config keys an adapter's setup_link reads, from its source."""
    path = os.path.join(_REPO, "AlLoRa", "Connectors", "Split", name + ".py")
    with open(path) as f:
        source = f.read()
    return set(re.findall(r"config\.get\(\s*'([a-zA-Z_]+)'", source))


@pytest.mark.parametrize("link,adapter", [("usb", "USB_adapter"), ("serial", "Serial_adapter"),
                                          ("wifi", "WiFi_adapter")])
def test_each_link_takes_the_settings_its_adapter_reads(link, adapter):
    """The table is written in the toolkit and the keys are read in the library, so the two
    would drift apart silently: a plan would carry a key the adapter never reads."""
    allowed = set(plan_module.LINKS[link]["keys"]) | set(plan_module.LINKS[link]["secrets"])
    assert allowed == _adapter_reads(adapter)
