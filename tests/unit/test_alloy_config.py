from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOY_CONFIG = REPO_ROOT / "config" / "alloy" / "config.alloy"
LOKI_CONFIG = REPO_ROOT / "config" / "loki" / "config.yaml"


def test_alloy_uses_file_tailing_instead_of_docker_http_stream():
    text = ALLOY_CONFIG.read_text(encoding="utf-8")

    # Avoid long-lived HTTP log streaming over docker-socket-proxy (HAProxy timeout -> unexpected EOF loop)
    assert "loki.source.docker" not in text
    assert 'loki.source.file "docker_logs"' in text
    assert "tail_from_end = true" in text

    # Container discovery & json-file path mapping
    assert 'discovery.docker "containers"' in text
    assert 'local.file_match "docker_files"' in text
    assert '"/var/lib/docker/containers/${1}/${1}-json.log"' in text

    # Self-monitoring and socket-proxy containers dropped before tailing
    assert ".*(alloy|loki|grafana|dozzle|watchdog|socket-proxy).*" in text
    assert 'action        = "drop"' in text

    # Docker JSON envelope unpacked and high-cardinality filename dropped
    assert "stage.docker {}" in text
    assert 'values = ["filename"]' in text


def test_alloy_drops_logs_older_than_loki_retention():
    alloy_text = ALLOY_CONFIG.read_text(encoding="utf-8")
    loki_cfg = yaml.safe_load(LOKI_CONFIG.read_text(encoding="utf-8"))

    assert loki_cfg["limits_config"]["reject_old_samples"] is True
    assert loki_cfg["limits_config"]["reject_old_samples_max_age"] == "168h"
    assert 'older_than          = "167h"' in alloy_text
    assert 'drop_counter_reason = "too_old"' in alloy_text
