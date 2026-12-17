"""The wizard fetches a missing firmware image from the latest release, and only a checked one.

A newcomer's first obstacle was the firmware itself: it is not in the repository, so the wizard
offered to flash a build that was never on the machine (reported by a user setting up a
testbed, 2026-12). These tests pin the fetch: it asks first, it keeps a file only when its
SHA-256 matches the one GitHub publishes, and a machine that cannot reach GitHub gets today's
behaviour (the board keeps what it runs) rather than an error.
"""
import hashlib
import io

import pytest

from tools.allora_provision import release
from tools.allora_provision.release import ReleaseError

from test_provision_setup import (EDGE_PORT, HUB_PORT, FakeWire, _ports, _run,  # noqa: F401
                                  a_bench)

IMAGE = b"\xe9" + b"firmware bytes" * 100
TARGET = "t3s3-sx127x"


def _asset(content=IMAGE, target=TARGET, digest=None):
    return {"name": "AlLoRa-{}-firmware.bin".format(target),
            "size": len(content),
            "digest": digest if digest is not None
            else "sha256:" + hashlib.sha256(content).hexdigest(),
            "browser_download_url": "https://example.invalid/{}.bin".format(target)}


def _release(*assets):
    return {"tag_name": "v3.0.0", "assets": list(assets)}


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _opener(content):
    return lambda request, timeout=None: _Response(content)


# --- the release module ----------------------------------------------------------------------

def test_the_asset_for_a_target_is_found_by_its_ci_name():
    other = _asset(target="t3s3-sx1262")
    wanted = _asset()
    assert release.find_asset(_release(other, wanted), TARGET) is wanted
    assert release.find_asset(_release(other), TARGET) is None


def test_a_download_whose_checksum_matches_is_kept(tmp_path):
    path = release.download(_asset(), str(tmp_path / "dl"), opener=_opener(IMAGE))
    assert open(path, "rb").read() == IMAGE
    assert path.endswith("AlLoRa-t3s3-sx127x-firmware.bin")


def test_a_download_whose_checksum_differs_is_refused_and_leaves_nothing(tmp_path):
    with pytest.raises(ReleaseError, match="checksum"):
        release.download(_asset(), str(tmp_path / "dl"), opener=_opener(IMAGE + b"tampered"))
    assert list((tmp_path / "dl").iterdir()) == []


def test_an_asset_with_no_published_checksum_is_not_downloaded(tmp_path):
    with pytest.raises(ReleaseError, match="checksum"):
        release.download(_asset(digest=""), str(tmp_path / "dl"), opener=_opener(IMAGE))


def test_an_unreachable_github_is_one_readable_error():
    def offline(request, timeout=None):
        raise OSError("nodename nor servname provided")

    with pytest.raises(ReleaseError, match="latest release"):
        release.latest_release(opener=offline)


# --- the wizard --------------------------------------------------------------------------------

def test_the_wizard_offers_the_missing_image_and_flashes_the_download(tmp_path, monkeypatch,
                                                                       capsys):
    downloaded = tmp_path / "AlLoRa-t3s3-sx127x-firmware.bin"
    fetched = []

    def fake_download(asset, folder, **kwargs):
        fetched.append((asset["name"], folder))
        downloaded.write_bytes(IMAGE)
        return str(downloaded)

    monkeypatch.setattr(release, "latest_release", lambda **k: _release(_asset()))
    monkeypatch.setattr(release, "download", fake_download)
    _ports(monkeypatch, EDGE_PORT, HUB_PORT)
    wire = FakeWire()
    # posture, edge, its hardware, the Hub's, firmware=1 (flash), download? (Enter = yes),
    # sf, freq, bw, go. Both boards share one target, so the download is asked once.
    code, tail = _run(("", "", "", "", "1", "", "", "", "", ""), tmp_path / "fleet", wire)

    assert code == 0, capsys.readouterr().out + tail
    assert [name for name, _ in fetched] == ["AlLoRa-t3s3-sx127x-firmware.bin"]
    assert "_dl_release-v3.0.0" in fetched[0][1]
    assert len(wire.flashed()) == 2
    assert all(str(downloaded) in call for call in wire.flashed())


def test_declining_the_download_keeps_what_the_boards_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(release, "latest_release", lambda **k: _release(_asset()))
    monkeypatch.setattr(release, "download",
                        lambda *a, **k: pytest.fail("downloaded after a no"))
    _ports(monkeypatch, EDGE_PORT, HUB_PORT)
    wire = FakeWire()
    code, tail = _run(("", "", "", "", "1", "n", "", "", "", ""), tmp_path / "fleet", wire)

    assert code == 0, capsys.readouterr().out + tail
    assert wire.flashed() == []


def test_with_github_out_of_reach_the_wizard_says_so_and_asks_nothing_more(tmp_path,
                                                                           monkeypatch, capsys):
    def offline(**kwargs):
        raise ReleaseError("could not read the latest release from GitHub (offline)")

    monkeypatch.setattr(release, "latest_release", offline)
    _ports(monkeypatch, EDGE_PORT, HUB_PORT)
    wire = FakeWire()
    code, tail = _run(("", "", "", "", "1", "", "", "", ""), tmp_path / "fleet", wire)

    said = capsys.readouterr().out
    assert code == 0, said + tail
    assert "could not read the latest release" in said
    assert wire.flashed() == []
