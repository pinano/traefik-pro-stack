import os

import pytest
import yaml

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
ALERTING_DIR = os.path.join(PROJECT_ROOT, 'config', 'grafana', 'provisioning', 'alerting')
RULES_FILE = os.path.join(ALERTING_DIR, 'rules.yaml')
# The Host Resources group lives in a .dist template rendered at boot
# (setup-grafana-alerting.sh); it must satisfy the same invariants.
HOST_RESOURCES_DIST = os.path.join(ALERTING_DIR, 'rules-host-resources.yaml.dist')


def _load_rules():
    with open(RULES_FILE) as f:
        doc = yaml.safe_load(f)
    with open(HOST_RESOURCES_DIST) as f:
        doc_hr = yaml.safe_load(f)
    return (
        [rule for group in doc['groups'] for rule in group['rules']]
        + [rule for group in doc_hr['groups'] for rule in group['rules']]
    )


def test_expr_datasource_models_are_complete():
    """Every '__expr__' step must carry a complete classic_conditions model.

    Grafana cannot evaluate a condition step whose model lacks 'refId' and
    'type: classic_conditions'; the rule gets stuck in Alerting (Error) with
    "invalid command type in expression" (PostgresDown regression in
    v2026.12.24: the block was hand-inserted without those two keys).
    """
    rules = _load_rules()
    assert rules, 'no alert rules found in rules.yaml'

    problems = []
    for rule in rules:
        for step in rule.get('data', []):
            if step.get('datasourceUid') != '__expr__':
                continue
            model = step.get('model') or {}
            if model.get('refId') != step.get('refId'):
                problems.append(
                    f"{rule.get('title')}: data[{step.get('refId')}] model.refId is "
                    f"{model.get('refId')!r}, expected {step.get('refId')!r}"
                )
            if model.get('type') != 'classic_conditions':
                problems.append(
                    f"{rule.get('title')}: data[{step.get('refId')}] model.type is "
                    f"{model.get('type')!r}, expected 'classic_conditions'"
                )
    assert not problems, 'incomplete __expr__ models: ' + '; '.join(problems)


def test_condition_points_to_existing_ref():
    """Each rule's condition must reference a refId present in its data steps."""
    for rule in _load_rules():
        ref_ids = {step.get('refId') for step in rule.get('data', [])}
        assert rule.get('condition') in ref_ids, (
            f"{rule.get('title')}: condition {rule.get('condition')!r} not in "
            f"data refIds {sorted(ref_ids)}"
        )
