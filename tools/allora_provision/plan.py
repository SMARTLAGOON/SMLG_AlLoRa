"""The plan: a file that says what a provisioning run will do, written before anything runs.

`setup` writes one and applies it; `apply` runs one written by anyone, the website included.
A flashed board is named by MAC, not by port, which changes on every reset; a computer running
the library is named by `host`. A node can be planned before its board exists, with neither;
`apply` refuses it then.

Radio settings are per link. The plan's `rf` is the deployment's default, the Hub starts on it,
and an Edge whose link differs carries its own `rf`. A Hub's entry carries none: it retunes to
each Edge in turn.

`tests/plan_samples/cases.json` holds sample plans with the verdict this module gives each one,
for any other program that writes plans (the control website) to check itself against.
"""
import importlib.util
import json
import math
import os

from tools.allora_provision.node_config import (DRIVERS, board_row, check_pair,
                                                check_session_id)

VERSION = 1

# What this run is doing to the deployment named by `fleet`.
#
#   scratch   nothing is there yet, or the operator is deliberately starting a new one. Both
#             ends are provisioned and the Hub is built from nothing.
#   extend    the deployment exists and stays running. New nodes are added to it, and the Hub
#             gets its roster updated rather than rebuilt.
MODES = ("scratch", "extend")

# The radio settings a plan carries. The rest of the connector block has never needed changing
# at the bench and the non-interactive commands take flags for all of it; a plan that had to
# spell nine values would be a config file with a different name.
RF_KEYS = ("sf", "freq", "bandwidth")

# The spreading factors a LoRa radio runs in the explicit-header mode AlLoRa uses.
SPREADING_FACTORS = (7, 8, 9, 10, 11, 12)

# The bandwidths in kHz a plan may ask for, all three taken by both LoRa drivers (the SX127x
# driver's `bw_converter`, the SX1262 driver's `setBandwidth`). 125 and 250 have carried a
# transfer on these boards (docs run 2026-08-05, SX127x pair); 500 has only been read back from
# the modem's register. The drivers take narrower ones too, from 10.4 kHz, which nobody has
# tried here. The control site keeps the same list.
BANDWIDTHS = (125, 250, 500)

_REQUIRED = ("mode", "fleet", "posture", "rf", "edges", "hub")

# What one node entry holds. `mac` (a flashed board) or `host` (a computer) is the board that will
# be it, and is the one field a plan may leave empty. `firmware` empty means this node keeps what
# it is running, which is a legitimate answer and the only safe one for a target this machine
# holds no image for. The last four are optional: an Edge's own `rf`, an Edge's `data_source`, a
# Hub's `data_sink`, and the `adapter` a computer reaches the air through.
_BASE_KEYS = ("mac", "name", "board", "radio", "firmware")
_ENTRY_KEYS = _BASE_KEYS + ("host", "rf", "data_source", "data_sink", "adapter")

# The adapter board a computer reaches the air through: a flashed board with a radio, and the link
# it runs over. Each link is one of the library's adapters, in AlLoRa/Connectors/Split/, and takes
# the settings that adapter's `setup_link` reads (tests/test_plan_samples.py keeps the two in
# step). A secret is read by the adapter board from its own config and is never in a plan. A new
# medium is one new adapter in the library and one new row here.
_ADAPTER_KEYS = ("mac", "board", "radio", "firmware", "link")
LINKS = {
    "usb": {"adapter": "USB_adapter",
            "keys": ("text_safe", "poll_ms", "log", "log_path"),
            "secrets": ()},
    "serial": {"adapter": "Serial_adapter",
               "keys": ("uartid", "baud", "tx", "rx", "bits", "parity", "stop", "timeout_char",
                        "timeout"),
               "secrets": ()},
    "wifi": {"adapter": "WiFi_adapter",
             "keys": ("mode", "ssid", "host", "port", "ip", "subnet_mask", "gateway",
                      "DNS_server"),
             "secrets": ("psw",)},
}

# Boundary keys a plan never carries, though the board reads them: the site shows a plan on
# screen and offers it as a download, so a secret is written on the box instead.
_SECRET_BOUNDARY_KEYS = ("token",)


def _hosted(node):
    """Whether this entry's board is a computer running the library, rather than a flashed one."""
    try:
        return board_row(node.get("board"))["provisioning"] == "hosted"
    except ValueError:
        return False


def _entry(node):
    """One node entry, carrying its own hardware and nothing the run-level fields already say.

    The five base keys are always written, so a reader can count on them, except the two that
    would contradict the entry: a computer is bound by `host`, not `mac`, and a node that reaches
    the air through an adapter has the adapter's radio, not one of its own. Every other key is
    kept as given, a key this toolkit does not know included, so `validate` refuses it out loud
    instead of it vanishing here.
    """
    entry = dict(node)
    for key in _BASE_KEYS:
        if key == "mac" and _hosted(node):
            continue
        if key == "radio" and "adapter" in node:
            continue
        entry.setdefault(key, None)
    if _hosted(node):
        entry.setdefault("host", None)
    return entry


def build(mode, fleet, posture, rf, edges, hub, session_id=None):
    """A plan document, in the order it reads best rather than the order it was built.

    `edges` and `hub` are node entries: a MAC, a name, a board, a radio and a firmware image.
    A name of None means the phase picks the default for the role, which is only ever right
    when the fleet holds no node under it. A MAC of None is a slot nobody has bound yet.
    """
    return {
        "version": VERSION,
        "mode": mode,
        "fleet": fleet,
        "posture": posture,
        "session_id": session_id,
        "rf": {key: rf[key] for key in RF_KEYS if key in rf},
        "edges": [_entry(e) for e in edges],
        "hub": _entry(hub),
    }


def validate(doc):
    """Return `doc` if it is a plan this toolkit can run, or raise saying what is wrong.

    Checked as a document, before a board is opened, because the alternative is a run that
    gets as far as flashing one board and then finds the second entry has no MAC.
    """
    if not isinstance(doc, dict):
        raise ValueError("a plan is a JSON object; this file holds {}".format(
            type(doc).__name__))

    version = doc.get("version")
    if version != VERSION:
        raise ValueError(
            "this plan says version {}, and this toolkit writes and runs version {}. A plan is "
            "not a config file to hand-upgrade: write a fresh one with `provision "
            "setup`.".format(version, VERSION))

    missing = [key for key in _REQUIRED if key not in doc]
    if missing:
        raise ValueError("this plan is missing: {}".format(", ".join(missing)))

    if doc["mode"] not in MODES:
        raise ValueError("mode must be one of {}, not '{}'".format(
            ", ".join(MODES), doc["mode"]))

    edges = doc["edges"]
    if not isinstance(edges, list) or not edges:
        raise ValueError(
            "a plan provisions at least one Edge. A plan that names only a Hub has nothing for "
            "it to poll, and the Hub phase refuses a fleet with no Edge in it.")

    _validate_rf(doc["rf"], "the plan's rf")

    for index, entry in enumerate([doc["hub"]] + list(edges)):
        where = "the hub" if index == 0 else "edge {}".format(index)
        if not isinstance(entry, dict):
            raise ValueError("{} is not a node entry; this plan holds {}".format(
                where, type(entry).__name__))
        _validate_keys(entry, where)
        _validate_hardware(entry, where)
        _validate_blocks(entry, where, "hub" if index == 0 else "edge")

    _validate_unique_hardware(doc)
    _validate_addressing(doc)

    names = [e.get("name") for e in edges if e.get("name")]
    clashing = sorted({name for name in names if names.count(name) > 1})
    if clashing:
        raise ValueError(
            "two Edges in this plan are called {}. In a fleet one name is one node: the "
            "registry keys a node's slot by its role and its name, so the second registration "
            "would update the first one's record instead of adding its own.".format(
                ", ".join(clashing)))
    return doc


def _validate_unique_hardware(doc):
    """One board is one node, and one computer is one node."""
    # An adapter is a board too, so its MAC counts: it cannot also be an Edge.
    bound = [entry["mac"] for entry in _entries(doc) if entry.get("mac")] + [
        entry["adapter"]["mac"] for entry in _entries(doc)
        if isinstance(entry.get("adapter"), dict) and entry["adapter"].get("mac")]
    repeated = sorted({mac for mac in bound if bound.count(mac) > 1})
    if repeated:
        raise ValueError(
            "the same board is named twice in this plan ({}). One board is one node: a board "
            "cannot be both an Edge and the Hub, and a second Edge needs a second "
            "board.".format(", ".join(repeated)))
    # A host name is compared without its case or a trailing dot, as name lookup does.
    hosts = [entry["host"].strip().rstrip(".").lower() for entry in _entries(doc)
             if isinstance(entry.get("host"), str) and entry["host"].strip()]
    shared = sorted({host for host in hosts if hosts.count(host) > 1})
    if shared:
        raise ValueError(
            "two nodes in this plan run on {}. One computer runs one node of a deployment, as "
            "one board does.".format(", ".join(shared)))


def _validate_addressing(doc):
    """A session id the board can compare as a number, and no two open Edges on one address.

    Checked here rather than left to the config builder, which refuses the same things only
    after the run has flashed, and so erased, the first board.
    """
    session_id = doc.get("session_id")
    if session_id is None:
        if doc["posture"] == "open":
            _refuse_shared_open_address(doc["edges"])
        return
    check_session_id(session_id)
    if doc["posture"] != "open":
        raise ValueError(
            "session_id is for the open posture. A {} node derives its address from its "
            "identity, so leave session_id out.".format(doc["posture"]))
    if len(doc["edges"]) > 1:
        raise ValueError(
            "session_id {} would be given to all {} Edges, and the Hub could not tell them "
            "apart. Leave it out and each open Edge takes the last byte of its own "
            "MAC.".format(session_id, len(doc["edges"])))


def _refuse_shared_open_address(edges):
    """Two open Edges whose MACs end in the same byte would answer to one address."""
    by_byte = {}
    for edge in edges:
        mac = (edge.get("mac") or "").lower()
        if mac:
            by_byte.setdefault(mac[-2:], []).append(mac)
    shared = sorted((low, macs) for low, macs in by_byte.items() if len(macs) > 1)
    if shared:
        low, macs = shared[0]
        raise ValueError(
            "the Edges {} both end in {}. An open node's address is the last byte of its MAC, "
            "so the Hub could not tell them apart. Use the secure posture, where each node is "
            "addressed by its own identity, or put one of them in another deployment.".format(
                " and ".join(macs), low))


def _entries(doc):
    """Every node this plan describes, Hub first, in the order the run reaches them."""
    return [doc["hub"]] + list(doc["edges"])


def _validate_keys(entry, where):
    """Refuse a key this toolkit does not know, rather than drop it.

    A dropped key is a setting that never reaches the board with no error said: before the
    entry learnt `rf`, a plan giving an Edge its own radio setting provisioned that Edge on the
    default, on a link its Hub could not hear.
    """
    unknown = sorted(key for key in entry if key not in _ENTRY_KEYS)
    if unknown:
        raise ValueError(
            "{} names {}, which this toolkit does not know. A node entry holds {}. A key it "
            "does not know is refused rather than ignored, because an ignored key is a setting "
            "that never reaches the board.".format(
                where, ", ".join("'{}'".format(key) for key in unknown), ", ".join(_ENTRY_KEYS)))


def _validate_rf(rf, name):
    """One link's setting: all three values, a spreading factor a LoRa radio runs, a bandwidth
    from `BANDWIDTHS`, and a frequency that is a positive number. Whether the radio supports
    that frequency is not checked here."""
    if not isinstance(rf, dict):
        raise ValueError("{} is not a block of {}.".format(name, ", ".join(RF_KEYS)))
    missing = [key for key in RF_KEYS if key not in rf]
    if missing:
        raise ValueError(
            "{} leaves out {}. A link's rf states all three, so nothing is taken from the "
            "default without saying so.".format(name, ", ".join(missing)))
    unknown = sorted(key for key in rf if key not in RF_KEYS)
    if unknown:
        raise ValueError("{} names {}, and holds only {}.".format(
            name, ", ".join(unknown), ", ".join(RF_KEYS)))
    # `type is int`, because 7.0 equals 7 and a board's driver is handed a float.
    if type(rf["sf"]) is not int or rf["sf"] not in SPREADING_FACTORS:
        raise ValueError("{} says sf {}, and a LoRa radio runs {}.".format(
            name, rf["sf"], ", ".join(str(sf) for sf in SPREADING_FACTORS)))
    for key, unit in (("freq", "MHz"), ("bandwidth", "kHz")):
        value = rf[key]
        # `json.load` reads Infinity and NaN, which no radio takes; NaN fails every comparison.
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(value) or value <= 0:
            raise ValueError("{} says {} {}, which is not a number of {}.".format(
                name, key, json.dumps(value), unit))
    if rf["bandwidth"] not in BANDWIDTHS:
        raise ValueError("{} says bandwidth {}, and a plan runs {} kHz.".format(
            name, json.dumps(rf["bandwidth"]), ", ".join(str(bw) for bw in BANDWIDTHS)))


def _validate_blocks(entry, where, role):
    """The optional blocks, each on the role it belongs to."""
    if "rf" in entry:
        if role == "hub":
            raise ValueError(
                "{} carries an rf. A Hub retunes to each Edge in turn, so its setting is the "
                "plan's default rf, and an Edge whose link differs carries its own.".format(
                    where))
        _validate_rf(entry["rf"], "{}'s rf".format(where))
    if role == "hub" and "data_source" in entry:
        raise ValueError(
            "{} carries a data_source. What a Hub serves each Edge is set per Edge in its "
            "roster, and a plan does not name it yet.".format(where))
    if role == "edge" and "data_sink" in entry:
        raise ValueError(
            "{} carries a data_sink, which is where an Edge puts downlink it receives, and a "
            "plan does not name downlink yet. Set it in the Edge's config on the box.".format(
                where))
    side = "data_sink" if role == "hub" else "data_source"
    if side in entry:
        _validate_boundary(entry[side], "{}'s {}".format(where, side), role)


_PROGRAM = []


def _node_program():
    """The program every v3 node runs, loaded once without running it: it owns the boundary
    kinds. It sits in this repository's examples, beside the toolkit."""
    if not _PROGRAM:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "examples", "v3_hello", "main.py")
        try:
            spec = importlib.util.spec_from_file_location("allora_v3_hello_main", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except (IOError, OSError, ImportError) as e:
            raise ValueError(
                "a boundary block is checked by the node program at {}, which could not be "
                "loaded ({}). Run the toolkit from a full checkout of the library.".format(
                    path, e))
        _PROGRAM.append(module)
    return _PROGRAM[0]


def _validate_boundary(block, name, role):
    """A boundary block, checked by the node program's own reader so the two cannot disagree.

    A board stops at boot on a kind or a key its program does not build; checking with the same
    function here stops the plan instead, before a board is flashed with it. On top of that, the
    plan's own rule: no secret.
    """
    if not isinstance(block, dict):
        raise ValueError("{} is not a block with a kind.".format(name))
    if "kind" in block and not isinstance(block["kind"], str):
        raise ValueError("{}.kind is {}, which is not the name of a kind.".format(
            name, json.dumps(block["kind"])))
    secrets = sorted(key for key in block if key in _SECRET_BOUNDARY_KEYS)
    if secrets:
        raise ValueError(
            "{} holds a {}. A plan never carries a secret: the website shows it on screen and "
            "anyone with the file reads it. Leave it out and write it in the config on the "
            "box.".format(name, ", ".join(secrets)))
    program = _node_program()
    table, reserved = ((program._SINK_KINDS, ("result_path",)) if role == "hub"
                       else (program._SOURCE_KINDS, ("queue_path",)))
    try:
        kind, args = program._boundary_args(block, table, name, reserved=reserved)
    except SystemExit as stop:
        raise ValueError(str(stop.args[0]) if stop.args else "{} is refused.".format(name))
    # The board refuses this when it builds the sink, which a host check must not do.
    if role == "hub" and kind == "http" and not args.get("url"):
        raise ValueError("{}.kind is 'http' but the block names no url, which has no "
                         "default.".format(name))


def _validate_hardware(entry, where):
    """What one node is made of, checked as a document before a board is opened.

    The radio is checked against the board rather than on its own, because the pair is what
    decides whether a config can be written: a board that cannot carry the radio is one
    refusal, and a board that can carry it with nobody having recorded the pins is another.

    A computer is the other kind of board: bound by `host`, given files rather than a firmware
    image, and with no radio of its own, so it carries exactly one of a radio or an adapter
    board.
    """
    if not entry.get("board"):
        _validate_pair(entry, where)
    if _hosted(entry):
        _validate_hosted(entry, where)
        return
    if entry.get("host"):
        raise ValueError(
            "{} is a {}, a flashed board, and names a host. A flashed board is bound by its MAC, "
            "which the bench reads off it; a host names a computer running the library.".format(
                where, entry["board"]))
    if "adapter" in entry:
        raise ValueError(
            "{} is a {}, which carries its own radio, and names an adapter. An adapter is how a "
            "computer, which has no radio, reaches the air: set board to computer, or drop the "
            "adapter.".format(where, entry.get("board")))
    _validate_pair(entry, where)


def _validate_pair(entry, where):
    """A flashed board and the radio soldered into it or hosted on it."""
    board, radio = entry.get("board"), entry.get("radio")
    if not board or not radio:
        raise ValueError(
            "{} names no {}. A node is a board and a radio, and neither follows from the other: "
            "two boards of the same model carry different chips, so a plan that named only one "
            "of them would describe half of this node.{}".format(
                where, "board" if not board else "radio",
                # A plan written when the radio was one field for the whole run reads exactly
                # like this, and it is likelier than a hand-written mistake.
                " A plan that names one radio for the whole run predates this: write a fresh "
                "one with `provision setup`." if not board and not radio else ""))
    if radio not in DRIVERS:
        raise ValueError("{} names radio '{}', and this toolkit knows {}.".format(
            where, radio, ", ".join(DRIVERS)))
    try:
        check_pair(board, radio)
    except ValueError as e:
        raise ValueError("{}: {}".format(where, e))


def _validate_hosted(entry, where):
    """A computer: bound by host, no firmware, and exactly one of a radio or an adapter.

    A radio of its own means a modem wired straight to the computer. The `computer` row lists
    none yet, because none is on the desk, so today a computer always needs an adapter and the
    radio branch below refuses whatever it is given.
    """
    board = entry["board"]
    host = entry.get("host")
    if host is not None and (not isinstance(host, str) or not host.strip()):
        raise ValueError("{} names host {}, which is not a host name or address.".format(
            where, json.dumps(host)))
    if entry.get("mac"):
        raise ValueError(
            "{} is a {}, bound by host, and names a MAC. A MAC names a flashed board on a serial "
            "port; a computer is reached by its host name or address.".format(where, board))
    if entry.get("firmware"):
        raise ValueError(
            "{} is a {}, which gets the library's files and a service rather than a firmware "
            "image. Leave firmware out.".format(where, board))
    radio, adapter = entry.get("radio"), entry.get("adapter")
    if radio is not None and adapter is not None:
        raise ValueError(
            "{} names both a radio and an adapter. A node carries exactly one: a radio of its "
            "own, or the adapter board whose radio it uses.".format(where))
    if adapter is None:
        if radio is None:
            raise ValueError(
                "{} is a {}, with no LoRa radio, and names no adapter. It reaches the air "
                "through an adapter board, such as a T3-S3 on USB.".format(where, board))
        if radio not in DRIVERS:
            raise ValueError("{} names radio '{}', and this toolkit knows {}.".format(
                where, radio, ", ".join(DRIVERS)))
        try:
            check_pair(board, radio)
        except ValueError as e:
            raise ValueError("{}: {}".format(where, e))
        return
    _validate_adapter(adapter, "{}'s adapter".format(where))


def _validate_adapter(adapter, where):
    """The flashed board a computer reaches the air through, and the link it runs over."""
    if not isinstance(adapter, dict):
        raise ValueError("{} is not a block; it names a board, a radio and a link.".format(where))
    link = adapter.get("link")
    if link not in LINKS:
        raise ValueError(
            "{} names link {}, and the library has an adapter for {}. A new medium is a new "
            "adapter in the library first.".format(
                where, json.dumps(link), ", ".join(sorted(LINKS))))
    row = LINKS[link]
    secrets = sorted(key for key in adapter if key in row["secrets"])
    if secrets:
        raise ValueError(
            "{} holds {}. The adapter board reads it from its own config, written on the board; "
            "a plan never carries a secret.".format(where, ", ".join(secrets)))
    unknown = sorted(key for key in adapter if key not in _ADAPTER_KEYS + row["keys"])
    if unknown:
        raise ValueError(
            "{} names {}, which a {} link does not take. It takes: {}.".format(
                where, ", ".join(unknown), link, ", ".join(row["keys"]) or "nothing but link"))
    board = adapter.get("board")
    if board and _hosted(adapter):
        raise ValueError(
            "{} is a {}. An adapter is a flashed board with a radio, such as a T3-S3.".format(
                where, board))
    _validate_pair(adapter, where)


def unbound(doc):
    """The slots this plan describes and no board has been assigned to yet."""
    absent = []
    for index, entry in enumerate(_entries(doc)):
        if not entry.get("mac") and not entry.get("host"):
            absent.append("the hub" if index == 0 else
                          (entry.get("name") or "edge {}".format(index)))
    return absent


def require_bound(doc):
    """Return `doc` if every slot names a board, or raise saying which ones do not.

    The refusal a design becomes a run at. A plan may be written with no hardware in the room,
    which is what lets a deployment be designed away from the bench; what may never happen is a
    flash aimed at a slot nobody has said which board fills.
    """
    absent = unbound(doc)
    if absent:
        raise ValueError(
            "this plan describes {} that no board is assigned to yet ({}). A plan can be "
            "written before the hardware is on the desk, and running one cannot: `provision "
            "setup` binds a design to the boards answering, and `provision ports` prints the "
            "MAC of each one.".format(
                "a slot" if len(absent) == 1 else "slots", ", ".join(absent)))
    return doc


def require_carried(doc):
    """Return `doc` if this toolkit can carry out everything it says, or raise naming what not.

    A plan may say more than `apply` can do yet: a boundary block, which the phases do not write
    into a config, and a node on a computer, whose path (copying files to a host and starting a
    service) is not built. Such a plan is valid and refused here, whole, before a board is
    flashed, because a half-applied plan is a board that comes up without a setting the
    website shows it has.
    """
    waiting = []
    for index, entry in enumerate(_entries(doc)):
        slot = entry.get("name") or ("the hub" if index == 0 else "edge {}".format(index))
        blocks = [key for key in ("data_source", "data_sink") if key in entry]
        if blocks:
            waiting.append("{} ({})".format(slot, ", ".join(blocks)))
        if _hosted(entry):
            waiting.append("{} (runs on a {})".format(slot, entry["board"]))
    if waiting:
        raise ValueError(
            "this plan is valid, and this toolkit cannot carry all of it out yet: {}. Writing a "
            "data_source or data_sink into a node's config, and setting up a node on a "
            "computer, are not built, so nothing is flashed rather than half of it.".format(
                "; ".join(waiting)))
    return doc


def read(path):
    """The plan at `path`, validated. Raises with the path in it when it cannot be read."""
    try:
        with open(path, "r") as f:
            doc = json.load(f)
    except (IOError, OSError) as e:
        raise ValueError("could not read the plan at {}: {}".format(path, e))
    except ValueError as e:
        raise ValueError("{} is not valid JSON: {}".format(path, e))
    return validate(doc)


def write(path, doc):
    """Write a plan, through a rename, and hand back the path.

    Committed the way the fleet's own files are, because a plan truncated by an interrupted
    write reads back as a plan that is missing fields rather than as a plan that is not there,
    and the second is much easier to act on.
    """
    validate(doc)
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory)
    temp = path + ".tmp"
    with open(temp, "w") as f:
        f.write(json.dumps(doc, indent=2) + "\n")
    os.replace(temp, path)
    return path


def macs(doc):
    """Every board this plan touches, Hub first, in the order the run reaches them."""
    return [entry["mac"] for entry in _entries(doc) if entry.get("mac")]


def ports_for(doc, boards):
    """Match the plan's MACs to the ports they are answering on right now.

    `boards` is what `look_for_boards` returns: `{"port", "mac"}` for every board answering a
    REPL. Every MAC has to be found before anything runs, so a plan naming a board nobody
    plugged in fails at the desk rather than halfway through, with one board provisioned and
    the other still holding whatever it held.

    An unbound plan is refused here too, and for the same reason one step earlier: a design
    nobody has bound names no board to look for, so matching it against the desk would report
    every slot as present and flash nothing.
    """
    require_bound(doc)
    answering = {}
    for board in boards:
        if board.get("mac"):
            answering[board["mac"]] = board["port"]

    ports = {}
    absent = []
    for mac in macs(doc):
        if mac in answering:
            ports[mac] = answering[mac]
        else:
            absent.append(mac)
    if absent:
        raise ValueError(
            "this plan names {} that {} not answering ({}). {} answering right now: {}. A plan "
            "addresses boards by MAC, so plug in the ones it names, or write a new plan for "
            "the boards on this desk.".format(
                "a board" if len(absent) == 1 else "boards",
                "is" if len(absent) == 1 else "are",
                ", ".join(absent),
                "Nothing is" if not answering else
                ("1 board is" if len(answering) == 1 else
                 "{} boards are".format(len(answering))),
                ", ".join("{} on {}".format(m, p) for m, p in sorted(answering.items()))
                or "none"))
    return ports
