from datetime import datetime, timezone
import io
import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from urllib.error import URLError

import pytest


SCRIPT_PATH = Path(__file__).parents[1] / ".github" / "scripts" / "update_requirements.py"
SPEC = spec_from_file_location("update_requirements", SCRIPT_PATH)
assert SPEC and SPEC.loader
UPDATE_REQUIREMENTS = module_from_spec(SPEC)
sys.modules[SPEC.name] = UPDATE_REQUIREMENTS
SPEC.loader.exec_module(UPDATE_REQUIREMENTS)


def release_file(upload_time: str, *, yanked: bool = False) -> dict:
    return {"upload_time_iso_8601": upload_time, "yanked": yanked}


def test_eligible_stable_versions_excludes_fresh_and_yanked_releases() -> None:
    releases = {
        "1.2.0": [release_file("2026-08-20T12:00:00Z")],
        "1.2.1": [release_file("2026-08-21T12:00:01Z")],
        "1.2.2": [release_file("2026-08-19T12:00:00Z", yanked=True)],
        "1.3.0rc1": [release_file("2026-08-01T12:00:00Z")],
    }

    eligible = UPDATE_REQUIREMENTS.eligible_stable_versions(
        releases,
        now=datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc),
    )

    assert eligible == ["1.2.0"]


def test_eligible_stable_versions_requires_all_files_to_reach_minimum_age() -> None:
    releases = {
        "2.0.0": [
            release_file("2026-08-20T11:59:00Z"),
            release_file("2026-08-21T12:01:00Z"),
        ]
    }

    eligible = UPDATE_REQUIREMENTS.eligible_stable_versions(
        releases,
        now=datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc),
    )

    assert eligible == []


@pytest.mark.parametrize(
    ("newer_paho", "paho_error"),
    [
        ("2.1.0", None),
        ("2.2.0", "unterschiedliche Paho-Versionen"),
        (None, "keine eindeutige Paho-Version"),
    ],
)
def test_update_uses_the_paho_pin_shared_by_supported_ha_releases(
    monkeypatch, tmp_path, newer_paho, paho_error
):
    package = "pytest-homeassistant"
    old = [release_file("2000-01-01T00:00:00Z")]
    recent = [release_file(datetime.now(timezone.utc).isoformat())]
    fresh = [release_file("2999-01-01T00:00:00Z")]
    newer_dependencies = ["homeassistant==2026.11.2"]
    if newer_paho is not None:
        newer_dependencies.append(f"paho-mqtt=={newer_paho}")
    responses = {
        f"https://pypi.org/pypi/{package}/json": {
            "releases": {"2026.11.1": old, "2026.11.2": recent, "2026.11.3": fresh},
        },
        f"https://pypi.org/pypi/{package}/2026.11.1/json": {
            "info": {"requires_dist": ["homeassistant==2026.11.1"]},
        },
        f"https://pypi.org/pypi/{package}/2026.11.2/json": {
            "info": {"requires_dist": newer_dependencies},
        },
        "https://pypi.org/pypi/homeassistant/json": {
            "releases": {"2026.11.1": old, "2026.11.2": recent, "2026.11.3": fresh},
        },
        "https://pypi.org/pypi/homeassistant/2026.11.1/json": {
            "info": {"requires_python": ">=3.14.2"},
        },
        "https://pypi.org/pypi/homeassistant/2026.11.2/json": {
            "info": {"requires_python": ">=3.14.2"},
        },
        "https://pypi.org/pypi/homeassistant/2026.9.3/json": {
            "info": {"requires_python": ">=3.13.2"},
        },
        "https://pypi.org/pypi/paho-mqtt/json": {
            "releases": {"2.1.0": old, "2.2.0": old},
        },
        ("https://raw.githubusercontent.com/home-assistant/core/2026.11.1/"
         "homeassistant/package_constraints.txt"):
            "paho-mqtt==2.1.0\n",
        ("https://raw.githubusercontent.com/home-assistant/core/2026.11.2/"
         "homeassistant/package_constraints.txt"):
            f"paho-mqtt=={newer_paho}\n" if newer_paho else "",
    }

    def urlopen(url, *, timeout):
        value = responses[url]
        return io.BytesIO((value if isinstance(value, str) else json.dumps(value)).encode())

    monkeypatch.setattr(UPDATE_REQUIREMENTS.urllib.request, "urlopen", urlopen)
    monkeypatch.chdir(tmp_path)
    requirements = tmp_path / "requirements_test.txt"
    requirements.write_text(
        f"homeassistant >= 2026.9.3\n{package} >= 2026.11.0\npaho-mqtt==2.1.0\n",
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("paho-mqtt==2.1.0\n", encoding="utf-8")
    readme = tmp_path / "README.md"
    readme.write_text(
        "- Python 3.13.2 oder neuer\n- Home Assistant 2026.9.3 oder neuer\n\n"
        "## Updates\n\nZuletzt erfolgreich getestet mit Home Assistant 2026.9.3.\n",
        encoding="utf-8",
    )

    manifest = tmp_path / UPDATE_REQUIREMENTS.MANIFEST_PATH
    manifest.parent.mkdir(parents=True)
    original_manifest = (
        '{"requirements": ["paho-mqtt>=2.1.0"], "version": "1.6.2"}\n'
    )
    manifest.write_text(original_manifest, encoding="utf-8")

    marketplace = tmp_path / "hacs.json"
    initial_metadata = {"name": "SensorBridge", "country": ["DE"], "homeassistant": "2026.9.3"}
    marketplace.write_text(json.dumps(initial_metadata), encoding="utf-8")

    assert UPDATE_REQUIREMENTS.fetch_pytest_ha_version() == "2026.11.2"
    assert UPDATE_REQUIREMENTS.main("2026.11.1") == 0
    assert requirements.read_text() == (
        f"homeassistant >= 2026.11.1\n{package} >= 2026.11.1\npaho-mqtt==2.1.0\n"
    )
    assert manifest.read_text(encoding="utf-8") == original_manifest
    assert (tmp_path / "requirements.txt").read_text() == "paho-mqtt==2.1.0\n"
    assert "Python 3.14.2 oder neuer" in readme.read_text()
    assert "Home Assistant 2026.11.1 oder neuer" in readme.read_text()
    assert "Zuletzt erfolgreich getestet mit Home Assistant 2026.11.1." in readme.read_text()
    assert json.loads(marketplace.read_text()) == {**initial_metadata, "homeassistant": "2026.11.1"}
    before = (requirements.read_bytes(), readme.read_bytes(), marketplace.read_bytes())
    assert UPDATE_REQUIREMENTS.main("2026.11.1") == 0
    assert before == (requirements.read_bytes(), readme.read_bytes(), marketplace.read_bytes())

    if paho_error:
        with pytest.raises(SystemExit, match=paho_error):
            UPDATE_REQUIREMENTS.main("2026.11.2")
        assert before == (requirements.read_bytes(), readme.read_bytes(), marketplace.read_bytes())
        assert manifest.read_text(encoding="utf-8") == original_manifest
        assert (tmp_path / "requirements.txt").read_text() == "paho-mqtt==2.1.0\n"
        return

    assert UPDATE_REQUIREMENTS.main("2026.11.2") == 0
    assert "Home Assistant 2026.11.1 oder neuer" in readme.read_text()
    assert "Zuletzt erfolgreich getestet mit Home Assistant 2026.11.2." in readme.read_text()
    assert marketplace.read_bytes() == before[2]


@pytest.mark.parametrize(
    ("minimum", "accepted"),
    [("2026.12.0", True), ("2026.11.3", True), ("2026.11.2", False), ("2027.1.0b1", False), (None, False)],
)
def test_marketplace_release_minimum(monkeypatch, tmp_path, minimum, accepted):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "hacs.json").write_text(json.dumps({"homeassistant": minimum}), encoding="utf-8")
    monkeypatch.setattr(
        UPDATE_REQUIREMENTS, "eligible_package_versions",
        lambda _: ["2026.11.2", "2026.12.0", "2026.11.3", "2027.1.0b1"],
    )

    if accepted:
        assert UPDATE_REQUIREMENTS.marketplace_release_minimum() == minimum
    else:
        with pytest.raises(SystemExit, match="Marketplace-Mindestversion"):
            UPDATE_REQUIREMENTS.marketplace_release_minimum()


@pytest.mark.parametrize("version", [None, "2026.11.1"])
def test_missing_test_stack_metadata_stops_before_editing(monkeypatch, tmp_path, version):
    monkeypatch.chdir(tmp_path)
    requirements = tmp_path / "requirements_test.txt"
    original = "homeassistant >= 2026.9.3\n"
    requirements.write_text(original, encoding="utf-8")
    monkeypatch.setattr(UPDATE_REQUIREMENTS, "fetch_pytest_ha_version", lambda: version)
    monkeypatch.setattr(UPDATE_REQUIREMENTS, "fetch_pytest_ha_requirements", lambda _: {"homeassistant": "2026.10.4"})

    message = "Kein stabiles Paar" if version is None else "dieselbe Version"
    with pytest.raises(SystemExit, match=message):
        UPDATE_REQUIREMENTS.main()

    assert requirements.read_text() == original


@pytest.mark.parametrize("tested_version", [None, "2026.10.1"])
def test_dependency_update_preserves_newer_successful_test_result(monkeypatch, tmp_path, tested_version):
    monkeypatch.chdir(tmp_path)
    readme = tmp_path / "README.md"
    readme.write_text(
        "- Python 3.13.2 oder neuer\n- Home Assistant 2026.9.3 oder neuer\n\n"
        "## Updates\n\nZuletzt erfolgreich getestet mit Home Assistant 2026.10.3.\n",
        encoding="utf-8",
    )

    if tested_version is None:
        UPDATE_REQUIREMENTS.update_readme("2026.10.2", [], "3.14.2")
    else:
        UPDATE_REQUIREMENTS.update_readme("2026.10.2", [], "3.14.2", tested_version)

    assert "Home Assistant 2026.10.2 oder neuer" in readme.read_text()
    assert "Zuletzt erfolgreich getestet mit Home Assistant 2026.10.3." in readme.read_text()


@pytest.mark.parametrize("metadata", [{}, {"requires_python": ">=3.14.2,<3.15"}, None])
def test_invalid_python_metadata_stops_before_editing(monkeypatch, tmp_path, metadata):
    monkeypatch.chdir(tmp_path)
    requirements = tmp_path / "requirements_test.txt"
    original = "homeassistant >= 2026.9.3\n"
    requirements.write_text(original, encoding="utf-8")
    monkeypatch.setattr(UPDATE_REQUIREMENTS, "fetch_pytest_ha_version", lambda: "2026.10.2")
    monkeypatch.setattr(
        UPDATE_REQUIREMENTS, "fetch_pytest_ha_requirements",
        lambda _: {"homeassistant": "2026.10.2"},
    )

    def package_info(package, version):
        if metadata is None:
            raise URLError("metadata unavailable")
        return metadata

    monkeypatch.setattr(UPDATE_REQUIREMENTS, "fetch_package_info", package_info)
    if metadata is None:
        with pytest.raises(URLError, match="metadata unavailable"):
            UPDATE_REQUIREMENTS.main()
    else:
        with pytest.raises(SystemExit, match="Nicht unterstützte Python-Anforderung"):
            UPDATE_REQUIREMENTS.main()

    assert requirements.read_text() == original
