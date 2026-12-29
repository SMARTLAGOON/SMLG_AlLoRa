"""A Disk_DataSink given a folder that does not exist yet must still save the file.

The node creates only its own configured `result_path` at startup. A sink built in code with
another path (the natural thing to write: `Disk_DataSink(result_path="Inbox")`) used to reach a
save that created only the last folder level, so the rename failed, the Hub never confirmed the
file, and the Edge offered it again on every visit (reported by a user writing a guide, 2026-12).
"""
from types import SimpleNamespace

import pytest

from AlLoRa.Data.Sinks.Disk_DataSink import Disk_DataSink

from test_data_sink import SOURCE_MAC, _received_file, _run_transfer


def test_a_disk_sink_on_a_folder_that_does_not_exist_yet_saves_the_file(tmp_path):
    payload = bytes(i % 256 for i in range(1000))
    inbox = tmp_path / "Inbox"
    assert not inbox.exists(), "the missing folder is the premise of this test"

    try:
        _run_transfer(tmp_path, payload, "v3.bin", data_sink=Disk_DataSink(str(inbox)))
    except AssertionError:
        pass    # the harness's own checks; the behaviour under test is the file below

    saved = inbox / SOURCE_MAC / "v3.bin"
    assert saved.exists(), "a Disk_DataSink on a missing folder did not save the file"
    assert saved.read_bytes() == payload


def test_a_disk_sink_does_not_create_the_folder_above_its_own(tmp_path):
    # `/sd` with no card mounted: creating it would put the file on the board's own flash,
    # and the Edge would be told it is safe.
    results = tmp_path / "Results"
    results.mkdir()
    file = _received_file(str(results / SOURCE_MAC), "d.bin", b"12345678", chunk_size=4)
    mount_point = tmp_path / "sd"

    with pytest.raises(OSError):
        Disk_DataSink(str(mount_point / "Inbox")).consume(
            file, SimpleNamespace(source=SOURCE_MAC))
    assert not mount_point.exists(), "a missing mount point was created as an ordinary folder"
