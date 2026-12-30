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


def test_backend_5xx_spike_rule():
    """The Backend5xxSpike rule must count absolute backend failures per site
    from the Traefik access logs in Loki: the global HighErrorRate ratio is
    diluted by aggregate traffic and misses single-domain bursts
    (client-a.com 2026-12-30: 55x503 in 2 minutes, unnoticed)."""
    with open(RULES_FILE) as f:
        doc = yaml.safe_load(f)
    rules = {r.get('title'): r for g in doc['groups'] for r in g['rules']}
    rule = rules.get('Backend5xxSpike')
    assert rule is not None, 'Backend5xxSpike rule missing from rules.yaml'

    query = next(step for step in rule['data'] if step.get('refId') == 'A')
    assert query['datasourceUid'] == 'loki', 'the rule must query Loki (access logs)'
    expr = query['model']['expr']
    assert 'status=~"502|503|504"' in expr, 'the query must match backend failures'
    assert 'sum by (host)' in expr, 'the query must group by site (host label)'
    assert '[5m]' in expr, 'the counting window must be 5 minutes'

    condition = next(step for step in rule['data'] if step.get('datasourceUid') == '__expr__')
    evaluator = condition['model']['conditions'][0]['evaluator']
    assert evaluator['params'] == [20], 'the threshold must be 20 errors'

    assert 'host' not in (rule.get('labels') or {}), \
        "a rule-level 'host' label would override the query's per-site host label in notifications"
