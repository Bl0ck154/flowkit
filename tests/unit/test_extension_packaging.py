import json
import stat
import sys
from pathlib import Path

from scripts import install_extension_policy as policy
from scripts import package_extension as package

EXPECTED_EXTENSION_ID = "omninmfjkhecnelaeokchhmfflakpdae"


def test_manifest_key_preserves_extension_identity():
    manifest = json.loads(
        (Path(__file__).parents[2] / "extension" / "manifest.json").read_text(encoding="utf-8")
    )
    assert package.extension_id_from_manifest_key(manifest["key"]) == EXPECTED_EXTENSION_ID


def test_policy_writer_is_readable_by_unprivileged_chrome(tmp_path, monkeypatch):
    release = tmp_path / "release.json"
    target = tmp_path / "managed" / "flowkit.json"
    release.write_text(
        json.dumps({"extension_id": EXPECTED_EXTENSION_ID, "version": "0.3.1"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "install_extension_policy.py",
            "--release-json",
            str(release),
            "--policy-file",
            str(target),
            "--update-url",
            "http://127.0.0.1:8110/updates.xml",
        ],
    )

    assert policy.main() == 0
    data = json.loads(target.read_text(encoding="utf-8"))
    update_url = "http://127.0.0.1:8110/updates.xml"
    assert data == {
        "ExtensionInstallForcelist": [
            f"{EXPECTED_EXTENSION_ID};{update_url}"
        ],
        "ExtensionSettings": {
            EXPECTED_EXTENSION_ID: {
                "installation_mode": "force_installed",
                "update_url": update_url,
                "override_update_url": True,
            },
        },
    }
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_managed_build_runs_nothing_inside_the_google_page(tmp_path):
    source = Path(__file__).parents[2] / "extension"
    target = tmp_path / "extension"
    package.stage_without_page_scripts(source, target)
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))

    assert all(entry.get("world") != "MAIN" for entry in manifest["content_scripts"])
    assert "web_accessible_resources" not in manifest
    for name in ("hijack_bypass.js", "recaptcha_enterprise.js", "recaptcha__en.js", "injected.js"):
        assert (source / name).exists() and not (target / name).exists()
    for entry in manifest["content_scripts"]:
        assert all((target / name).exists() for name in entry["js"])
    assert (target / manifest["background"]["service_worker"]).exists()
    assert package.extension_id_from_manifest_key(manifest["key"]) == EXPECTED_EXTENSION_ID
