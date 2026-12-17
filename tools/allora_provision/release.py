"""The firmware images CI attaches to each GitHub release, fetched for a board that needs one.

The images are not in the repository, so a newcomer's first wizard run used to offer a flash of
a build that was never on the machine. This module reads the latest release and downloads one
image, keeping it only when its SHA-256 matches the one GitHub publishes for the asset: a file
that is about to be written over a board's whole flash is not taken on trust.
"""
import hashlib
import json
import os
import urllib.request

REPO = "SMARTLAGOON/SMLG_AlLoRa"
LATEST_URL = "https://api.github.com/repos/{}/releases/latest".format(REPO)
_HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "allora-provision"}


class ReleaseError(Exception):
    """A release that could not be read or an image that could not be fetched, in one line."""


def asset_name(target):
    """The name CI gives a target's image, as `setup.image_for` matches it."""
    return "AlLoRa-{}-firmware.bin".format(target)


def latest_release(opener=urllib.request.urlopen, timeout=15):
    """The latest release's JSON, as the GitHub API returns it. No token: the repo is public."""
    try:
        with opener(urllib.request.Request(LATEST_URL, headers=_HEADERS),
                    timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as e:
        raise ReleaseError("could not read the latest release from GitHub ({})".format(e))


def find_asset(release, target):
    """This target's image in a release, or None when the release carries none."""
    name = asset_name(target)
    for asset in release.get("assets", ()):
        if asset.get("name") == name:
            return asset
    return None


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def download(asset, folder, opener=urllib.request.urlopen, timeout=300):
    """Fetch one asset into `folder` and return its path, or raise with nothing left behind.

    Written to a `.part` file first and renamed only once the checksum matches, so the wizard's
    image search (which takes any `.bin`) can never pick up a half or a wrong download.
    """
    digest = asset.get("digest") or ""
    if not digest.startswith("sha256:"):
        raise ReleaseError("GitHub publishes no checksum for {}, so it was not "
                           "downloaded".format(asset.get("name")))
    expected = digest.split(":", 1)[1]
    os.makedirs(folder, exist_ok=True)
    final = os.path.join(folder, asset["name"])
    partial = final + ".part"
    checksum = hashlib.sha256()
    try:
        request = urllib.request.Request(asset["browser_download_url"],
                                         headers={"User-Agent": _HEADERS["User-Agent"]})
        with opener(request, timeout=timeout) as response, open(partial, "wb") as f:
            while True:
                block = response.read(65536)
                if not block:
                    break
                checksum.update(block)
                f.write(block)
    except Exception as e:
        _remove(partial)
        raise ReleaseError("the download of {} failed ({})".format(asset["name"], e))
    if checksum.hexdigest() != expected:
        _remove(partial)
        raise ReleaseError("{} did not match the checksum GitHub publishes for it, so it was "
                           "deleted".format(asset["name"]))
    os.replace(partial, final)
    return final
