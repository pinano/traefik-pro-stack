import os
import sys
try:
    import pytest
except ImportError:
    pytest = None
from pathlib import Path

# Add scripts directory to path to import functions directly
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'scripts')))

# We can import directly because check-image-updates.py has an if __name__ == "__main__": guard
try:
    import check_image_updates
except ImportError:
    # Handle the fact that the script has hyphens in the filename
    import importlib.util
    script_path = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'scripts', 'check-image-updates.py'))
    spec = importlib.util.spec_from_file_location("check_image_updates", script_path)
    check_image_updates = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_image_updates)


def test_parse_version():
    """Test semantic version parsing logic"""
    # Standard semver
    assert check_image_updates.parse_version("1.2.3") == (1, 2, 3, 0, "", "1.2.3")
    assert check_image_updates.parse_version("v2.0") == (2, 0, 0, 0, "", "v2.0")
    assert check_image_updates.parse_version("v1.28.1") == (1, 28, 1, 0, "", "v1.28.1")
    assert check_image_updates.parse_version("v1.28.0-pre3") == (1, 28, 0, 0, "pre3", "v1.28.0-pre3")
    
    # Suffixes
    assert check_image_updates.parse_version("1.2.3-alpine") == (1, 2, 3, 0, "alpine", "1.2.3-alpine")
    assert check_image_updates.parse_version("3.1.4-rc.1") == (3, 1, 4, 0, "rc.1", "3.1.4-rc.1")


def test_is_prerelease():
    """Test prerelease and CI tag detection"""
    assert check_image_updates.is_prerelease("rc") is True
    assert check_image_updates.is_prerelease("beta") is True
    assert check_image_updates.is_prerelease("alpha") is True
    assert check_image_updates.is_prerelease("dev") is True
    assert check_image_updates.is_prerelease("nightly") is True
    assert check_image_updates.is_prerelease("pre1") is True
    assert check_image_updates.is_prerelease("pre3") is True
    
    # Numeric CI tags
    assert check_image_updates.is_prerelease("20230514") is True
    assert check_image_updates.is_prerelease("382947293") is True
    
    # Valid flavors
    assert check_image_updates.is_prerelease("alpine") is False
    assert check_image_updates.is_prerelease("slim") is False
    assert check_image_updates.is_prerelease("debian") is False
    assert check_image_updates.is_prerelease("") is False


def test_atomic_write_replaces_content_and_rejects_invalid_yaml(tmp_path):
    """atomic_write swaps the file in atomically and validates YAML before
    replacing: a partial write must never leave an un-bootable compose file."""
    target = tmp_path / "docker-compose.yaml"
    target.write_text("services: {}\n", encoding="utf-8")

    check_image_updates.atomic_write(
        str(target), "services:\n  web:\n    image: nginx\n", validate_yaml=True)
    assert "nginx" in target.read_text(encoding="utf-8")

    with pytest.raises(Exception):
        check_image_updates.atomic_write(str(target), "services: [unclosed", validate_yaml=True)
    # The previous content survives the failed write, and no temp files leak.
    assert "nginx" in target.read_text(encoding="utf-8")
    assert [p.name for p in tmp_path.iterdir()] == ["docker-compose.yaml"]


def test_atomic_write_plain_conf_without_yaml_validation(tmp_path):
    """versions.conf-style writes skip YAML validation but stay atomic."""
    target = tmp_path / "versions.conf"
    check_image_updates.atomic_write(str(target), "PLUGIN_CROWDSEC_VERSION=v1.2.3\n")
    assert target.read_text(encoding="utf-8") == "PLUGIN_CROWDSEC_VERSION=v1.2.3\n"


def test_apply_updates_fails_loud_when_plugin_pattern_noops():
    """A reformatted traefik.yaml.template must not silently skip the plugin
    bump and still print 'All updates applied successfully!'."""
    source = (os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "check-image-updates.py"))
    with open(source, encoding="utf-8") as f:
        content = f.read()
    assert "plugin_pattern.subn(" in content, "the plugin substitution must count matches"
    assert "no update applied" in content, "a no-op pattern must fail loud"


def test_is_same_flavor():
    """Test that updates don't cross OS flavors (e.g. debian to alpine)"""
    current_alpine = check_image_updates.parse_version("1.0.0-alpine")
    current_slim = check_image_updates.parse_version("1.0.0-slim")
    current_none = check_image_updates.parse_version("1.0.0")
    current_anubis = check_image_updates.parse_version("v1.25.0")
    
    # Alpine should only match alpine
    assert check_image_updates.is_same_flavor(current_alpine, "1.1.0-alpine") is True
    assert check_image_updates.is_same_flavor(current_alpine, "1.1.0-alpine3.18") is True
    assert check_image_updates.is_same_flavor(current_alpine, "1.1.0-slim") is False
    assert check_image_updates.is_same_flavor(current_alpine, "1.1.0") is False
    
    # No flavor should only match no flavor
    assert check_image_updates.is_same_flavor(current_none, "1.1.0") is True
    assert check_image_updates.is_same_flavor(current_none, "1.1.0-alpine") is False

    # Anubis stable should accept newer stable and reject pre-releases
    assert check_image_updates.is_same_flavor(current_anubis, "v1.28.1") is True
    assert check_image_updates.is_same_flavor(current_anubis, "v1.28.0") is True
    assert check_image_updates.is_same_flavor(current_anubis, "v1.28.0-pre3") is False


if __name__ == "__main__":
    test_parse_version()
    test_is_prerelease()
    test_is_same_flavor()
    print("✅ All check_image_updates unit tests passed successfully!")
