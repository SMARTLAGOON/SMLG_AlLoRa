"""A newcomer must learn where the firmware is before the first command that needs it.

The firmware images are not in the repository or its zip: CI attaches them to each release. A
user who starts from a zip and opens `firmware/` found nothing there saying so (reported by a
user setting up a testbed, 2026-12). These checks keep the pointer ahead of the first command in
the two places people start from, and keep the list of file names in step with the targets.
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RELEASES = "https://github.com/SMARTLAGOON/SMLG_AlLoRa/releases/latest"


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _targets():
    base = os.path.join(ROOT, "firmware", "targets")
    return sorted(n for n in os.listdir(base) if os.path.isdir(os.path.join(base, n)))


def test_readme_points_at_the_release_before_the_wizard_runs():
    text = _read("README.md")
    first_command = text.index("python3 tools/provision.py")
    assert RELEASES in text[:first_command]


def test_firmware_folder_says_the_images_are_not_in_it_before_any_code():
    text = _read("firmware", "README.md")
    before_code = text.split("```", 1)[0]
    assert RELEASES in before_code


def test_every_target_has_its_file_named_where_people_start():
    readme = _read("README.md")
    firmware = _read("firmware", "README.md")
    for target in _targets():
        name = "AlLoRa-{}-firmware.bin".format(target)
        assert name in readme, name
        assert name in firmware, name
