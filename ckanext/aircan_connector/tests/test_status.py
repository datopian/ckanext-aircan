# Pure unit tests for aircan_status: access check and what it returns.
# CKAN is stubbed by importing test_precision_check, which installs the stubs.
import json

import pytest

from ckanext.aircan_connector.tests import test_precision_check  # noqa: F401  (installs stubs)
from ckanext.aircan_connector.logic import action  # noqa: E402

NotAuthorized = type('NotAuthorized', (Exception,), {})

TASK = {
    'state': 'pending',
    'last_updated': '2026-11-20T07:57:54.275565',
    'error': '{}',
    'value': json.dumps({'dag_run_id': 'run-1', 'logs': [{'message': 'queued'}]}),
}

DAG_RUN = {
    'dag_run_id': 'run-1',
    'state': 'failed',
    'start_date': '2026-11-20T07:57:50+00:00',
    'end_date': '2026-11-20T07:57:55+00:00',
    'conf': {'ckan_config': {'api_key': 'secret-token',
                             'ckan_s3_secret_access_key': 'secret-key'}},
}


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def check_access(name, context, data_dict):
        seen.append(name)
        if context.get('deny'):
            raise NotAuthorized()

    monkeypatch.setattr(action, 'check_access', check_access)
    monkeypatch.setattr(action.p.toolkit, 'get_action', lambda name: lambda c, d: dict(TASK),
                        raising=False)
    monkeypatch.setattr(action, 'aircan_dag_status',
                        lambda dag, run: {'airflow_api_aircan_status': dict(DAG_RUN)})
    return seen


def test_aircan_status_checks_access(calls):
    with pytest.raises(NotAuthorized):
        action.aircan_status({'deny': True}, {'id': 'res-1'})
    assert calls == ['aircan_status']


def test_aircan_status_never_returns_dag_conf(calls):
    result = action.aircan_status({}, {'id': 'res-1'})
    assert result['status'] == 'error'  # Airflow "failed" maps to "error"
    assert result['dag_run_id'] == 'run-1'
    assert result['end_date'] == DAG_RUN['end_date']
    assert 'conf' not in result
    assert 'secret' not in json.dumps(result)
