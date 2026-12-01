import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from src import business_functions as business
from src.user_workspace import add_task_id


@pytest.mark.parametrize('payload', [[], [{'category_id': 1}], {},
    {'task_id': 'other', 'status': 'done', 'result_count': 0, 'results': []},
    {'task_id': 'task', 'status': 'running', 'result_count': 0, 'results': []},
    {'task_id': 'task', 'status': 'done', 'result_count': 2, 'results': []},
    {'task_id': 'task', 'status': 'done', 'result_count': True, 'results': [{}]},
    {'task_id': 'task', 'status': 'done', 'result_count': 0},
    {'task_id': 'task', 'status': 'done', 'result_count': 1, 'results': ['bad']}])
def test_reject_invalid_or_legacy_results(payload):
    with pytest.raises(business.VideoAnalysisError):
        business._results_from_response(httpx.Response(200, json=payload), expected_task_id='task')


@pytest.mark.parametrize('results', [[], [{'category_id': 1, 'is_detected': True}]])
def test_preserves_unified_result(results):
    payload = dict(task_id='task', status='done', result_count=len(results), results=results)
    assert business._results_from_response(httpx.Response(200, json=payload), expected_task_id='task') == payload


@pytest.fixture
def api(tmp_path, monkeypatch):
    posts = []
    gets = []
    models = {
        'train-a': dict(task_id='train-a', status='done', model_id='model-a', metadata={
            'model_id': 'model-a', 'scenario': 'fire_inspection', 'status': 'ready'}),
        'train-b': dict(task_id='train-b', status='done', model_id='model-b', metadata={
            'model_id': 'model-b', 'scenario': 'fire_inspection', 'status': 'ready'}),
    }
    def handler(request):
        if request.method == 'POST':
            posts.append(request)
            return httpx.Response(200, json={'task_id': f'analysis-{len(posts)}'})
        gets.append(request)
        return httpx.Response(200, json=models[request.url.path.rsplit('/', 1)[-1]])
    original = httpx.Client
    monkeypatch.setattr(business.httpx, 'Client', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setenv('VIDEO_ANALYSIS_API', 'http://unified.test')
    monkeypatch.setenv('MODEL_TRAINING_API', 'http://unified.test')
    (tmp_path / 'video.mp4').write_bytes(b'video')
    return posts, gets, models, dict(workspace_root=tmp_path, timeout_seconds=1, operation_scope='session')


@pytest.mark.parametrize('ref_type', ['upload_file', 'local_file', 'cos_file'])
def test_transmits_model_and_scenario_and_deduplicates_by_model(api, tmp_path, ref_type):
    posts, gets, models, options = api
    for task in models:
        add_task_id(tmp_path, 'training', task)
    args = dict(scenario='fire_inspection', video_ref={'type': ref_type, 'path': 'video.mp4'}, model_ref='model-a')
    first = json.loads(business.submit_video_analysis(args, **options)[0])
    repeated = json.loads(business.submit_video_analysis(args, **options)[0])
    assert first['task_id'] == repeated['task_id'] and repeated['idempotency_replayed']
    args['model_ref'] = 'model-b'
    second = json.loads(business.submit_video_analysis(args, **options)[0])
    assert second['task_id'] != first['task_id'] and len(posts) == 2
    assert second['model_ref'] == 'model-b'
    if ref_type == 'upload_file':
        body = posts[1].content.decode()
        assert 'name="scenario"' in body and 'fire_inspection' in body
        assert 'name="model_ref"' in body and 'model-b' in body
    else:
        assert posts[1].url.params['scenario'] == 'fire_inspection'
        assert posts[1].url.params['model_ref'] == 'model-b'
    assert 'idempotency_key' not in str(posts[1].url)
    assert b'idempotency_key' not in posts[1].content


def test_unowned_model_is_rejected_without_request(api):
    posts, gets, _, options = api
    with pytest.raises(business.VideoAnalysisError, match='current user'):
        business.submit_video_analysis(dict(scenario='fire_inspection', model_ref='model-a',
            video_ref={'type': 'cos_file', 'path': 'v.mp4'}), **options)
    assert not posts and not gets


@pytest.mark.parametrize('change', ['pending', 'wrong_scenario', 'not_ready', 'wrong_task', 'wrong_model'])
def test_model_must_be_completed_ready_and_match_identity(api, tmp_path, change):
    posts, _, models, options = api
    add_task_id(tmp_path, 'training', 'train-a')
    item = models['train-a']
    if change == 'pending': item['status'] = 'pending'
    if change == 'wrong_scenario': item['metadata']['scenario'] = 'other'
    if change == 'not_ready': item['metadata']['status'] = 'pending'
    if change == 'wrong_task': item['task_id'] = 'other'
    if change == 'wrong_model': item['model_id'] = 'other'
    with pytest.raises(business.VideoAnalysisError):
        business.submit_video_analysis(dict(scenario='fire_inspection', model_ref='model-a',
            video_ref={'type': 'cos_file', 'path': 'v.mp4'}), **options)
    assert not posts
