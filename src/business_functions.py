"""Business-facing Analysis, Processing, and Model Training Functions."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import threading
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

import httpx

from .user_workspace import add_task_id, read_task_ids, read_tasks, update_task_status, require_task, contained


VIDEO_ANALYSIS_API_ENV = 'VIDEO_ANALYSIS_API'
VIDEO_PROCESSING_API_ENV = 'VIDEO_PROCESSING_API'
MODEL_TRAINING_API_ENV = 'MODEL_TRAINING_API'
SUPPORTED_SCENARIOS = frozenset({'fire_inspection'})
VIDEO_REF_TYPES = frozenset({'upload_file', 'local_file', 'cos_file'})

_BUSINESS_TASK_STATUSES = frozenset({'pending', 'running', 'done', 'failed'})

_BUSINESS_FUNCTIONS_DIRECTORY = Path('.port_sessions') / 'business_functions'
_ANALYSIS_IDEMPOTENCY_FILE = 'video_analysis_idempotency.json'
_ANALYSIS_IDEMPOTENCY_LOCK_FILE = 'video_analysis_idempotency.lock'
_ANALYSIS_PROCESS_LOCK = threading.Lock()
_PROCESSING_IDEMPOTENCY_FILE = 'video_processing_idempotency.json'
_PROCESSING_IDEMPOTENCY_LOCK_FILE = 'video_processing_idempotency.lock'
_PROCESSING_PROCESS_LOCK = threading.Lock()
_TRAINING_IDEMPOTENCY_FILE = 'model_training_idempotency.json'
_TRAINING_IDEMPOTENCY_LOCK_FILE = 'model_training_idempotency.lock'
_TRAINING_PROCESS_LOCK = threading.Lock()



class VideoAnalysisError(RuntimeError):
    """Raised when a video-analysis Function cannot complete a request."""


class VideoProcessingError(RuntimeError):
    """Raised when a video-processing operation cannot be completed."""


class ModelTrainingError(RuntimeError):
    """Raised when a model-training operation cannot be completed."""


def _require_string(
    container: dict[str, Any],
    key: str,
    *,
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> str:
    value = container.get(key)
    if not isinstance(value, str) or not value:
        raise error_type(f'{key} must be a non-empty string')
    return value


def _validate_idempotency_key(key: str, video_name: str, scenario: str) -> None:
    prefix = f'{video_name}-{scenario}-'
    if not key.startswith(prefix):
        raise VideoAnalysisError(
            'idempotency_key must use the format '
            f'{video_name}-{scenario}-YYMMDD-HHMMSS'
        )
    timestamp = key[len(prefix) :]
    try:
        parsed = datetime.strptime(timestamp, '%y%m%d-%H%M%S')
    except ValueError as exc:
        raise VideoAnalysisError(
            'idempotency_key timestamp contains an invalid calendar date or 24-hour time'
        ) from exc
    if parsed.strftime('%y%m%d-%H%M%S') != timestamp:
        raise VideoAnalysisError(
            'idempotency_key timestamp must use the exact zero-padded YYMMDD-HHMMSS format'
        )


def _predict_endpoint(base_url: str) -> str:
    normalized = base_url.strip().rstrip('/')
    if not normalized:
        raise VideoAnalysisError(
            f'{VIDEO_ANALYSIS_API_ENV} is required to submit video analysis'
        )
    if '://' not in normalized:
        normalized = f'http://{normalized}'
    return f'{normalized}/predict'


def _processing_endpoint(base_url: str) -> str:
    normalized = base_url.strip().rstrip('/')
    if not normalized:
        raise VideoProcessingError(
            f'{VIDEO_PROCESSING_API_ENV} is required to submit video processing'
        )
    if '://' not in normalized:
        normalized = f'http://{normalized}'
    return f'{normalized}/process'


def _training_endpoint(base_url: str) -> str:
    normalized = base_url.strip().rstrip('/')
    if not normalized:
        raise ModelTrainingError(
            f'{MODEL_TRAINING_API_ENV} is required to submit model training'
        )
    if '://' not in normalized:
        normalized = f'http://{normalized}'
    return f'{normalized}/train'


def _status_endpoint(
    base_url: str,
    task_id: str,
    *,
    api_env: str = VIDEO_ANALYSIS_API_ENV,
    operation: str = 'video analysis',
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> str:
    normalized = base_url.strip().rstrip('/')
    if not normalized:
        raise error_type(
            f'{api_env} is required to query {operation} status'
        )
    if '://' not in normalized:
        normalized = f'http://{normalized}'
    return f'{normalized}/status/{task_id}'


def _result_endpoint(
    base_url: str,
    task_id: str,
    *,
    api_env: str = VIDEO_ANALYSIS_API_ENV,
    operation: str = 'video analysis',
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> str:
    normalized = base_url.strip().rstrip('/')
    if not normalized:
        raise error_type(
            f'{api_env} is required to query {operation} result'
        )
    if '://' not in normalized:
        normalized = f'http://{normalized}'
    return f'{normalized}/result/{task_id}'


def _resolve_uploaded_video(
    raw_path: str,
    workspace_root: Path,
    *,
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = workspace_root.resolve() / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise error_type(f'uploaded video file was not found: {raw_path!r}') from exc
    try:
        contained(workspace_root, resolved)
    except ValueError as exc:
        raise error_type('uploaded video must be inside the current user workspace') from exc
    if not resolved.is_file():
        raise error_type(f'uploaded video path is not a regular file: {raw_path!r}')
    return resolved


def _task_id_from_response(
    response: httpx.Response,
    *,
    operation: str = 'video analysis',
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> str:
    try:
        payload = response.json()
    except ValueError as exc:
        raise error_type(f'{operation} API returned invalid JSON') from exc
    if not isinstance(payload, dict):
        raise error_type(f'{operation} API response must be a JSON object')
    task_id = payload.get('task_id')
    if not isinstance(task_id, str) or not task_id:
        raise error_type(f'{operation} API response is missing task_id')
    return task_id


def _status_from_response(
    response: httpx.Response,
    *,
    operation: str = 'video analysis',
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> str:
    try:
        payload = response.json()
    except ValueError as exc:
        raise error_type(f'{operation} status API returned invalid JSON') from exc
    if not isinstance(payload, dict):
        raise error_type(f'{operation} status API response must be a JSON object')
    status = payload.get('status')
    if not isinstance(status, str) or not status:
        raise error_type(f'{operation} status API response is missing status')
    return status


def _results_from_response(response: httpx.Response, *, expected_task_id: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise VideoAnalysisError('video analysis result API returned invalid JSON') from exc
    if not isinstance(payload, dict):
        raise VideoAnalysisError('video analysis result API response must be a JSON object; legacy arrays are unsupported')
    if payload.get('task_id') != expected_task_id:
        raise VideoAnalysisError('video analysis result task_id must match the requested task')
    if payload.get('status') != 'done':
        raise VideoAnalysisError('video analysis result status must be done')
    results = payload.get('results')
    if not isinstance(results, list) or any(not isinstance(item, dict) for item in results):
        raise VideoAnalysisError('video analysis results must be an array of JSON objects')
    count = payload.get('result_count')
    if type(count) is not int or count != len(results):
        raise VideoAnalysisError('video analysis result_count must match the results length')
    return payload


def _post_local_video(endpoint: str, local_path: str, timeout_seconds: float, *, scenario: str, model_ref: str | None = None) -> str:
    try:
        with httpx.Client(timeout=timeout_seconds) as client:
            response = client.post(endpoint, params={'filepath': local_path, 'scenario': scenario, **({'model_ref': model_ref} if model_ref else {})})
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise VideoAnalysisError(f'video analysis API returned HTTP {status_code}') from exc
    except httpx.HTTPError as exc:
        raise VideoAnalysisError(f'failed to call video analysis API: {exc}') from exc

    return _task_id_from_response(response)


def _post_uploaded_video(endpoint: str, upload_path: Path, timeout_seconds: float, *, scenario: str, model_ref: str | None = None) -> str:
    content_type = mimetypes.guess_type(upload_path.name)[0] or 'application/octet-stream'
    try:
        with upload_path.open('rb') as video_file:
            with httpx.Client(timeout=timeout_seconds) as client:
                response = client.post(
                    endpoint,
                    files={'file': (upload_path.name, video_file, content_type)},
                    data={'scenario': scenario, **({'model_ref': model_ref} if model_ref else {})},
                )
                response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise VideoAnalysisError(f'video analysis API returned HTTP {status_code}') from exc
    except httpx.HTTPError as exc:
        raise VideoAnalysisError(f'failed to call video analysis API: {exc}') from exc
    except OSError as exc:
        raise VideoAnalysisError(f'failed to read uploaded video: {exc}') from exc

    return _task_id_from_response(response)


def _post_uploaded_videos(
    endpoint: str,
    upload_paths: list[Path],
    timeout_seconds: float,
    *, scenario: str,
) -> str:
    try:
        with ExitStack() as stack:
            files = []
            for upload_path in upload_paths:
                video_file = stack.enter_context(upload_path.open('rb'))
                content_type = (
                    mimetypes.guess_type(upload_path.name)[0]
                    or 'application/octet-stream'
                )
                files.append(('file', (upload_path.name, video_file, content_type)))
            with httpx.Client(timeout=timeout_seconds) as client:
                response = client.post(endpoint, files=files, data={'scenario': scenario})
                response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise VideoProcessingError(
            f'video processing API returned HTTP {status_code}'
        ) from exc
    except httpx.HTTPError as exc:
        raise VideoProcessingError(
            f'failed to call video processing API: {exc}'
        ) from exc
    except OSError as exc:
        raise VideoProcessingError(f'failed to read uploaded video: {exc}') from exc

    return _task_id_from_response(
        response,
        operation='video processing',
        error_type=VideoProcessingError,
    )


def _post_model_training(
    endpoint: str,
    request_payload: dict[str, str],
    timeout_seconds: float,
) -> str:
    try:
        with httpx.Client(timeout=timeout_seconds) as client:
            response = client.post(endpoint, json=request_payload)
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise ModelTrainingError(
            f'model training API returned HTTP {status_code}'
        ) from exc
    except httpx.HTTPError as exc:
        raise ModelTrainingError(
            f'failed to call model training API: {exc}'
        ) from exc

    return _task_id_from_response(
        response,
        operation='model training',
        error_type=ModelTrainingError,
    )


def _post_cos_video(endpoint: str, cos_path: str, timeout_seconds: float, *, scenario: str, model_ref: str | None = None) -> str:
    try:
        with httpx.Client(timeout=timeout_seconds) as client:
            response = client.post(endpoint, params={'cos_filepath': cos_path, 'scenario': scenario, **({'model_ref': model_ref} if model_ref else {})})
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise VideoAnalysisError(f'video analysis API returned HTTP {status_code}') from exc
    except httpx.HTTPError as exc:
        raise VideoAnalysisError(f'failed to call video analysis API: {exc}') from exc

    return _task_id_from_response(response)


def _get_backend_status(
    endpoint: str,
    timeout_seconds: float,
    *,
    operation: str = 'video analysis',
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> str:
    try:
        with httpx.Client(timeout=timeout_seconds) as client:
            response = client.get(endpoint)
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise error_type(
            f'{operation} status API returned HTTP {status_code}'
        ) from exc
    except httpx.HTTPError as exc:
        raise error_type(f'failed to call {operation} status API: {exc}') from exc

    return _status_from_response(
        response,
        operation=operation,
        error_type=error_type,
    )


def _get_backend_result(
    endpoint: str,
    timeout_seconds: float,
    *, expected_task_id: str,
) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=timeout_seconds) as client:
            response = client.get(endpoint)
            if response.status_code == 202:
                raise VideoAnalysisError('video analysis result is not ready (HTTP 202)')
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise VideoAnalysisError(f'video analysis result API returned HTTP {status_code}') from exc
    except httpx.HTTPError as exc:
        raise VideoAnalysisError(f'failed to call video analysis result API: {exc}') from exc

    return _results_from_response(response, expected_task_id=expected_task_id)


def _get_processing_backend_manifest(
    endpoint: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=timeout_seconds) as client:
            response = client.get(endpoint)
            if response.status_code == 202:
                raise VideoProcessingError(
                    'video processing result is not ready (HTTP 202)'
                )
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise VideoProcessingError(
            f'video processing result API returned HTTP {status_code}'
        ) from exc
    except httpx.HTTPError as exc:
        raise VideoProcessingError(
            f'failed to call video processing result API: {exc}'
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise VideoProcessingError(
            'video processing result API returned invalid JSON'
        ) from exc
    if not isinstance(payload, dict):
        raise VideoProcessingError(
            'video processing result API response must be a JSON object'
        )
    manifest = payload.get('manifest')
    if not isinstance(manifest, dict):
        raise VideoProcessingError(
            'video processing result API response is missing manifest'
        )
    dataset_id = manifest.get('dataset_id')
    if not isinstance(dataset_id, str) or not dataset_id:
        raise VideoProcessingError(
            'video processing result API manifest is missing dataset_id'
        )
    return manifest


def _get_model_training_backend_metadata(
    endpoint: str,
    timeout_seconds: float,
    *, expected_task_id: str | None = None,
) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=timeout_seconds) as client:
            response = client.get(endpoint)
            if response.status_code == 202:
                raise ModelTrainingError(
                    'model training result is not ready (HTTP 202)'
                )
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise ModelTrainingError(
            f'model training result API returned HTTP {status_code}'
        ) from exc
    except httpx.HTTPError as exc:
        raise ModelTrainingError(
            f'failed to call model training result API: {exc}'
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise ModelTrainingError(
            'model training result API returned invalid JSON'
        ) from exc
    if not isinstance(payload, dict):
        raise ModelTrainingError(
            'model training result API response must be a JSON object'
        )
    if expected_task_id is not None and (payload.get('task_id') != expected_task_id or payload.get('status') != 'done'):
        raise ModelTrainingError('model source task must match and be completed')
    metadata = payload.get('metadata')
    if not isinstance(metadata, dict):
        raise ModelTrainingError(
            'model training result API response is missing metadata'
        )
    model_id = metadata.get('model_id')
    if not isinstance(model_id, str) or not model_id:
        raise ModelTrainingError(
            'model training result API metadata is missing model_id'
        )
    if expected_task_id is not None and payload.get('model_id') != model_id:
        raise ModelTrainingError('model result identity does not match metadata')
    return metadata


def _read_registry(
    workspace_root: Path,
    *,
    registry_file: str = _ANALYSIS_IDEMPOTENCY_FILE,
    operation: str = 'video-analysis',
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> dict[str, Any]:
    """Read the persisted idempotency registry, or return an empty registry."""
    registry_path = (
        workspace_root.resolve()
        / _BUSINESS_FUNCTIONS_DIRECTORY
        / registry_file
    )
    if not registry_path.exists():
        return {'version': 1, 'entries': {}}
    try:
        payload = json.loads(registry_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise error_type(f'failed to read {operation} idempotency state: {exc}') from exc
    if not isinstance(payload, dict) or not isinstance(payload.get('entries'), dict):
        raise error_type(f'{operation} idempotency state has an invalid format')
    return payload


def _write_registry(
    workspace_root: Path,
    registry: dict[str, Any],
    *,
    registry_file: str = _ANALYSIS_IDEMPOTENCY_FILE,
    operation: str = 'video-analysis',
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> None:
    """Persist the idempotency registry using an atomic file replacement."""
    state_dir = workspace_root.resolve() / _BUSINESS_FUNCTIONS_DIRECTORY
    registry_path = state_dir / registry_file
    temporary_path = state_dir / f'.{registry_file}.{os.getpid()}.tmp'
    try:
        temporary_path.write_text(
            json.dumps(registry, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
            encoding='utf-8',
        )
        os.chmod(temporary_path, 0o600)
        temporary_path.replace(registry_path)
    except OSError as exc:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise error_type(f'failed to persist {operation} idempotency state: {exc}') from exc


def _reserve_submission(
    arguments: dict[str, Any],
    registry: dict[str, Any],
    request: dict[str, Any],
    *,
    workspace_root: Path,
    operation_scope: str | None,
    endpoint: str,
    registry_file: str,
    operation: str,
    error_type: type[RuntimeError],
) -> tuple[str, dict[str, Any] | None]:
    """Reserve an operation before network I/O. Caller holds the registry lock.

    Automatic keys belong to a session, endpoint and input fingerprint. A repeat
    references a completed submission's task ID, so retrying the repeat itself
    resolves to the same operation. Legacy application-supplied keys still work.
    """
    entries = registry.setdefault('entries', {})
    repeat_of = arguments.get('repeat_of_task_id')
    if repeat_of is not None and (not isinstance(repeat_of, str) or not repeat_of):
        raise error_type('repeat_of_task_id must be a non-empty task ID')
    if 'idempotency_key' in arguments:
        if repeat_of is not None:
            raise error_type('do not combine idempotency_key and repeat_of_task_id')
        key = _require_string(arguments, 'idempotency_key', error_type=error_type)
    else:
        if not operation_scope:
            raise error_type('automatic idempotency requires a Harness operation_scope')
        identity = json.dumps(
            [operation_scope, endpoint, request], sort_keys=True, separators=(',', ':')
        )
        base = hashlib.sha256(identity.encode()).hexdigest()
        operations = registry.setdefault('automatic_operations', {})
        selector = base
        if repeat_of is not None:
            parent = next(
                (entry for entry in entries.values()
                 if entry.get('task_id') == repeat_of
                 and entry.get('scope') == operation_scope
                 and entry.get('endpoint') == endpoint
                 and entry.get('request') == request),
                None,
            )
            if parent is None:
                raise error_type(
                    'repeat_of_task_id must reference a known submission in this '
                    'session with the same inputs and endpoint'
                )
            selector = hashlib.sha256(
                json.dumps([base, repeat_of]).encode()
            ).hexdigest()
        key = operations.get(selector)
        if key is None:
            key = f'{operation}-{uuid4().hex}'
            operations[selector] = key
            # Ordinary follow-up submissions reuse the most recently requested run.
            operations[base] = key
    existing = entries.get(key)
    if existing is not None:
        if existing.get('request') != request:
            raise error_type(
                f'idempotency_key has already been used for a different {operation} request'
            )
        if existing.get('endpoint', endpoint) != endpoint:
            raise error_type('idempotency_key has already been used for a different endpoint')
        if 'task_id' not in existing:
            raise error_type(
                f'{operation} submission outcome is unknown; the prior request may '
                'have reached the backend. Do not resubmit automatically. Reconcile '
                'with the backend before starting another operation.'
            )
        return key, existing
    entries[key] = {
        'request': request,
        'scope': operation_scope,
        'endpoint': endpoint,
        'state': 'submitting',
    }
    _write_registry(
        workspace_root, registry, registry_file=registry_file,
        operation=operation, error_type=error_type,
    )
    return key, None


def _render_analysis_submit_result(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2),
        {
            'action': 'submit_video_analysis',
            'task_id': payload['task_id'],
            'status': payload['status'],
            'scenario': payload['scenario'],
            'idempotency_key': payload['idempotency_key'],
            'idempotency_replayed': payload['idempotency_replayed'],
        },
    )


def _render_processing_submit_result(
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2),
        {
            'action': 'submit_video_processing',
            'task_id': payload['task_id'],
            'status': payload['status'],
            'scenario': payload['scenario'],
            'idempotency_key': payload['idempotency_key'],
            'idempotency_replayed': payload['idempotency_replayed'],
        },
    )


def _render_training_submit_result(
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2),
        {
            'action': 'submit_model_training',
            'task_id': payload['task_id'],
            'status': payload['status'],
            'scenario': payload['scenario'],
            'idempotency_key': payload['idempotency_key'],
            'idempotency_replayed': payload['idempotency_replayed'],
        },
    )


def _render_status_result(
    payload: dict[str, Any],
    *,
    action: str = 'get_video_analysis_status',
) -> tuple[str, dict[str, Any]]:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2),
        {
            'action': action,
            'task_id': payload['task_id'],
            'status': payload['status'],
            'is_terminal': payload['is_terminal'],
            'result_ready': payload['result_ready'],
        },
    )


def _render_analysis_result(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2),
        {
            'action': 'get_video_analysis_result',
            'task_id': payload['task_id'],
            'status': payload['status'],
            'result_count': payload['result_count'],
        },
    )


def _render_processing_result(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2),
        {
            'action': 'get_video_processing_result',
            'task_id': payload['task_id'],
            'status': payload['status'],
            'dataset_id': payload['dataset_id'],
        },
    )


def _render_training_result(
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2),
        {
            'action': 'get_model_training_result',
            'task_id': payload['task_id'],
            'status': payload['status'],
            'model_id': payload['model_id'],
        },
    )


@contextmanager
def _locked_registry(
    workspace_root: Path,
    *,
    registry_file: str = _ANALYSIS_IDEMPOTENCY_FILE,
    lock_filename: str = _ANALYSIS_IDEMPOTENCY_LOCK_FILE,
    process_lock: threading.Lock = _ANALYSIS_PROCESS_LOCK,
    operation: str = 'video-analysis',
    error_type: type[RuntimeError] = VideoAnalysisError,
) -> Iterator[dict[str, Any]]:
    """Lock the idempotency registry while it is being read or updated."""
    state_dir = workspace_root.resolve() / _BUSINESS_FUNCTIONS_DIRECTORY
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = state_dir / lock_filename
    with process_lock:
        with lock_path.open('a+', encoding='utf-8') as lock_file:
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            try:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            except ImportError:
                fcntl = None  # type: ignore[assignment]
            try:
                yield _read_registry(
                    workspace_root,
                    registry_file=registry_file,
                    operation=operation,
                    error_type=error_type,
                )
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _require_owned_task(workspace_root: Path, module: str, task_id: str, error_type) -> None:
    try:
        require_task(workspace_root, module, task_id)
    except (ValueError, OSError) as exc:
        raise error_type(str(exc)) from exc


def _persist_task_submission(workspace_root, module, payload, inputs, *, error_type):
    # Initialize pending only for new IDs; replay must preserve checked status.
    try:
        add_task_id(workspace_root, module, payload['task_id'])
    except (ValueError, OSError) as exc:
        raise error_type(f'failed to save task ID; backend task is {payload["task_id"]}: {exc}') from exc


def _validate_ready_dataset_manifest(workspace_root, dataset_ref, scenario, timeout_seconds):
    # Resolve this user's dataset from live processing results, not local files.
    failures = []
    for task_id in read_task_ids(workspace_root, 'processing'):
        endpoint = _result_endpoint(
            os.environ.get(VIDEO_PROCESSING_API_ENV, ''), task_id,
            api_env=VIDEO_PROCESSING_API_ENV, operation='video processing',
            error_type=ModelTrainingError,
        )
        try:
            manifest = _get_processing_backend_manifest(endpoint, timeout_seconds)
        except VideoProcessingError as exc:
            failures.append(str(exc))
            continue
        if manifest.get('dataset_id') != dataset_ref:
            continue
        if manifest.get('scenario') != scenario:
            raise ModelTrainingError('dataset scenario does not match training scenario')
        if manifest.get('status') != 'ready':
            raise ModelTrainingError('dataset is not ready for training')
        return
    if failures:
        raise ModelTrainingError('dataset could not be verified from live processing results; some queries failed or are not ready')
    raise ModelTrainingError('dataset_id was not found in the current user processing results')


def _validate_ready_model_metadata(workspace_root, model_ref, scenario, timeout_seconds):
    """Authorize models through the current user's recorded training tasks only."""
    failures = []
    for task_id in read_task_ids(workspace_root, 'training'):
        endpoint = _result_endpoint(
            os.environ.get(MODEL_TRAINING_API_ENV, ''), task_id,
            api_env=MODEL_TRAINING_API_ENV, operation='model training', error_type=VideoAnalysisError,
        )
        try:
            metadata = _get_model_training_backend_metadata(endpoint, timeout_seconds, expected_task_id=task_id)
        except ModelTrainingError as exc:
            failures.append(str(exc))
            continue
        if metadata.get('model_id') != model_ref:
            continue
        if metadata.get('scenario') != scenario or metadata.get('status') != 'ready':
            raise VideoAnalysisError('model is not ready or scenario does not match')
        return
    if failures:
        raise VideoAnalysisError('model could not be verified from the current user training results')
    raise VideoAnalysisError('model_id was not found in the current user training results')


def _get_business_task_status(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
    api_env: str,
    operation: str,
    task_module: str,
    action: str,
    error_type: type[RuntimeError],
) -> tuple[str, dict[str, Any]]:
    """Query a user-owned task and refresh its cached index status."""
    task_id = _require_string(
        arguments,
        'task_id',
        error_type=error_type,
    )
    _require_owned_task(workspace_root, task_module, task_id, error_type)
    endpoint = _status_endpoint(
        os.environ.get(api_env, ''),
        task_id,
        api_env=api_env,
        operation=operation,
        error_type=error_type,
    )
    status = _get_backend_status(
        endpoint,
        timeout_seconds,
        operation=operation,
        error_type=error_type,
    )
    if status not in _BUSINESS_TASK_STATUSES:
        raise error_type(
            f'{operation} status API returned unsupported status {status!r}'
        )
    try:
        update_task_status(workspace_root, task_module, task_id, status)
    except (ValueError, OSError) as exc:
        raise error_type(f'failed to update task status index for {task_id}: {exc}') from exc

    payload = {
        'task_id': task_id,
        'status': status,
        'is_terminal': status in {'done', 'failed'},
        'result_ready': status == 'done',
    }
    return _render_status_result(payload, action=action)


def submit_video_analysis(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
    operation_scope: str | None = None,
    base_url: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Submit a video reference to the asynchronous analysis pipeline.

    ``local_file`` is a path visible to the video-analysis server and is sent
    through the ``filepath`` query parameter. ``upload_file`` is a path visible
    to the Agent Harness server and is sent as multipart file content.
    ``cos_file`` is passed through the ``cos_filepath`` query parameter without
    path validation. local_file must be inside the backend incoming directory.
    scenario and optional owned model_ref are sent to the unified backend.
    """

    scenario = _require_string(arguments, 'scenario')
    if scenario not in SUPPORTED_SCENARIOS:
        raise VideoAnalysisError(
            f'unsupported scenario {scenario!r}; supported scenarios: '
            f'{", ".join(sorted(SUPPORTED_SCENARIOS))}'
        )

    model_ref = None
    if 'model_ref' in arguments:
        model_ref = _require_string(arguments, 'model_ref')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', model_ref):
            raise VideoAnalysisError('model_ref must be a valid model identifier')
        _validate_ready_model_metadata(workspace_root, model_ref, scenario, timeout_seconds)

    video_ref = arguments.get('video_ref')
    if not isinstance(video_ref, dict):
        raise VideoAnalysisError('video_ref must be an object')
    ref_type = _require_string(video_ref, 'type')
    if ref_type not in VIDEO_REF_TYPES:
        raise VideoAnalysisError(
            f'unsupported video_ref.type {ref_type!r}; expected one of: '
            f'{", ".join(sorted(VIDEO_REF_TYPES))}'
        )
    raw_path = _require_string(video_ref, 'path')
    if ref_type == 'upload_file':
        upload_path = _resolve_uploaded_video(raw_path, workspace_root)
        video_name = upload_path.stem
        stat = upload_path.stat()
        request_video_ref = {
            'type': ref_type,
            'path': str(upload_path),
            'size_bytes': stat.st_size,
            'modified_time_ns': stat.st_mtime_ns,
        }
    else:
        upload_path = None
        video_name = Path(raw_path).stem
        request_video_ref = {
            'type': ref_type,
            'path': raw_path,
        }

    if 'idempotency_key' in arguments:
        _validate_idempotency_key(
            _require_string(arguments, 'idempotency_key'), video_name, scenario
        )

    endpoint = _predict_endpoint(base_url or os.environ.get(VIDEO_ANALYSIS_API_ENV, ''))
    request_fingerprint = {
        'scenario': scenario,
        'video_ref': request_video_ref,
        **({'model_ref': model_ref} if model_ref else {}),
    }

    with _locked_registry(workspace_root) as registry:
        entries = registry.setdefault('entries', {})
        idempotency_key, existing = _reserve_submission(
            arguments, registry, request_fingerprint,
            workspace_root=workspace_root, operation_scope=operation_scope,
            endpoint=endpoint, registry_file=_ANALYSIS_IDEMPOTENCY_FILE,
            operation='video-analysis', error_type=VideoAnalysisError,
        )
        if existing is not None:
            response_payload = {
                'task_id': existing['task_id'], 'scenario': scenario,
                **({'model_ref': model_ref} if model_ref else {}),
                'idempotency_key': idempotency_key, **{'video_ref': {'type': ref_type, 'path': raw_path}},
            }
            response_payload['status'] = 'pending'
            response_payload['idempotency_replayed'] = True
            _persist_task_submission(
                workspace_root,
                'analysis',
                response_payload,
                {'video_ref': dict(response_payload['video_ref'])},
                error_type=VideoAnalysisError,
            )
            return _render_analysis_submit_result(response_payload)

        if upload_path is None:
            if ref_type == 'cos_file':
                task_id = _post_cos_video(endpoint, raw_path, timeout_seconds, scenario=scenario, model_ref=model_ref)
            else:
                task_id = _post_local_video(endpoint, raw_path, timeout_seconds, scenario=scenario, model_ref=model_ref)
        else:
            task_id = _post_uploaded_video(endpoint, upload_path, timeout_seconds, scenario=scenario, model_ref=model_ref)
        response_payload = {
            'task_id': task_id,
            'status': 'pending',
            'scenario': scenario,
            **({'model_ref': model_ref} if model_ref else {}),
            'video_ref': {
                'type': ref_type,
                'path': raw_path,
            },
            'idempotency_key': idempotency_key,
            'idempotency_replayed': False,
        }
        entries[idempotency_key].update({
            'task_id': task_id,
            'state': 'submitted',
        })
        _write_registry(workspace_root, registry)

    _persist_task_submission(
        workspace_root,
        'analysis',
        response_payload,
        {'video_ref': dict(response_payload['video_ref'])},
        error_type=VideoAnalysisError,
    )
    return _render_analysis_submit_result(response_payload)


def submit_video_processing(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
    operation_scope: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Upload raw Harness-hosted videos for labeling and dataset preparation."""
    scenario = _require_string(
        arguments,
        'scenario',
        error_type=VideoProcessingError,
    )
    if scenario not in SUPPORTED_SCENARIOS:
        raise VideoProcessingError(
            f'unsupported scenario {scenario!r}; supported scenarios: '
            f'{", ".join(sorted(SUPPORTED_SCENARIOS))}'
        )

    raw_video_refs = arguments.get('raw_video_refs')
    if not isinstance(raw_video_refs, list) or not raw_video_refs:
        raise VideoProcessingError('raw_video_refs must be a non-empty array')
    if any(not isinstance(raw_path, str) or not raw_path for raw_path in raw_video_refs):
        raise VideoProcessingError('raw_video_refs items must be non-empty strings')

    upload_paths = [
        _resolve_uploaded_video(
            raw_path,
            workspace_root,
            error_type=VideoProcessingError,
        )
        for raw_path in raw_video_refs
    ]
    request_video_refs = []
    for upload_path in upload_paths:
        stat = upload_path.stat()
        request_video_refs.append(
            {
                'path': str(upload_path),
                'size_bytes': stat.st_size,
                'modified_time_ns': stat.st_mtime_ns,
            }
        )

    endpoint = _processing_endpoint(
        os.environ.get(VIDEO_PROCESSING_API_ENV, '')
    )
    request_fingerprint = {
        'scenario': scenario,
        'raw_video_refs': request_video_refs,
    }

    with _locked_registry(
        workspace_root,
        registry_file=_PROCESSING_IDEMPOTENCY_FILE,
        lock_filename=_PROCESSING_IDEMPOTENCY_LOCK_FILE,
        process_lock=_PROCESSING_PROCESS_LOCK,
        operation='video-processing',
        error_type=VideoProcessingError,
    ) as registry:
        entries = registry.setdefault('entries', {})
        idempotency_key, existing = _reserve_submission(
            arguments, registry, request_fingerprint,
            workspace_root=workspace_root, operation_scope=operation_scope,
            endpoint=endpoint, registry_file=_PROCESSING_IDEMPOTENCY_FILE,
            operation='video-processing', error_type=VideoProcessingError,
        )
        if existing is not None:
            response_payload = {
                'task_id': existing['task_id'], 'scenario': scenario,
                'idempotency_key': idempotency_key, **{'raw_video_refs': list(raw_video_refs)},
            }
            response_payload['status'] = 'pending'
            response_payload['idempotency_replayed'] = True
            _persist_task_submission(
                workspace_root,
                'processing',
                response_payload,
                {'raw_video_refs': list(response_payload['raw_video_refs'])},
                error_type=VideoProcessingError,
            )
            return _render_processing_submit_result(response_payload)

        task_id = _post_uploaded_videos(endpoint, upload_paths, timeout_seconds, scenario=scenario)
        response_payload = {
            'task_id': task_id,
            'status': 'pending',
            'scenario': scenario,
            'raw_video_refs': list(raw_video_refs),
            'idempotency_key': idempotency_key,
            'idempotency_replayed': False,
        }
        entries[idempotency_key].update({
            'task_id': task_id,
            'state': 'submitted',
        })
        _write_registry(
            workspace_root,
            registry,
            registry_file=_PROCESSING_IDEMPOTENCY_FILE,
            operation='video-processing',
            error_type=VideoProcessingError,
        )

    _persist_task_submission(
        workspace_root,
        'processing',
        response_payload,
        {'raw_video_refs': list(response_payload['raw_video_refs'])},
        error_type=VideoProcessingError,
    )
    return _render_processing_submit_result(response_payload)


def submit_model_training(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
    operation_scope: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Submit model training using a processed dataset reference."""
    scenario = _require_string(
        arguments,
        'scenario',
        error_type=ModelTrainingError,
    )
    if scenario not in SUPPORTED_SCENARIOS:
        raise ModelTrainingError(
            f'unsupported scenario {scenario!r}; supported scenarios: '
            f'{", ".join(sorted(SUPPORTED_SCENARIOS))}'
        )
    dataset_ref = _require_string(
        arguments,
        'dataset_ref',
        error_type=ModelTrainingError,
    )
    _validate_ready_dataset_manifest(
        workspace_root,
        dataset_ref,
        scenario,
        timeout_seconds,
    )
    endpoint = _training_endpoint(
        os.environ.get(MODEL_TRAINING_API_ENV, '')
    )
    request_payload = {
        'scenario': scenario,
        'dataset_ref': dataset_ref,
    }
    request_fingerprint = {
        'scenario': scenario,
        'dataset_ref': dataset_ref,
    }

    with _locked_registry(
        workspace_root,
        registry_file=_TRAINING_IDEMPOTENCY_FILE,
        lock_filename=_TRAINING_IDEMPOTENCY_LOCK_FILE,
        process_lock=_TRAINING_PROCESS_LOCK,
        operation='model-training',
        error_type=ModelTrainingError,
    ) as registry:
        entries = registry.setdefault('entries', {})
        idempotency_key, existing = _reserve_submission(
            arguments, registry, request_fingerprint,
            workspace_root=workspace_root, operation_scope=operation_scope,
            endpoint=endpoint, registry_file=_TRAINING_IDEMPOTENCY_FILE,
            operation='model-training', error_type=ModelTrainingError,
        )
        if existing is not None:
            response_payload = {
                'task_id': existing['task_id'], 'scenario': scenario,
                'idempotency_key': idempotency_key, **{'dataset_ref': dataset_ref},
            }
            response_payload['status'] = 'pending'
            response_payload['idempotency_replayed'] = True
            _persist_task_submission(
                workspace_root,
                'training',
                response_payload,
                {'dataset_ref': response_payload['dataset_ref']},
                error_type=ModelTrainingError,
            )
            return _render_training_submit_result(response_payload)

        task_id = _post_model_training(
            endpoint,
            request_payload,
            timeout_seconds,
        )
        response_payload = {
            'task_id': task_id,
            'status': 'pending',
            'scenario': scenario,
            'dataset_ref': dataset_ref,
            'idempotency_key': idempotency_key,
            'idempotency_replayed': False,
        }
        entries[idempotency_key].update({
            'task_id': task_id,
            'state': 'submitted',
        })
        _write_registry(
            workspace_root,
            registry,
            registry_file=_TRAINING_IDEMPOTENCY_FILE,
            operation='model-training',
            error_type=ModelTrainingError,
        )

    _persist_task_submission(
        workspace_root,
        'training',
        response_payload,
        {'dataset_ref': response_payload['dataset_ref']},
        error_type=ModelTrainingError,
    )
    return _render_training_submit_result(response_payload)


def get_video_analysis_status(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
) -> tuple[str, dict[str, Any]]:
    """Query and normalize the current state of a video-analysis task."""
    return _get_business_task_status(
        arguments,
        workspace_root=workspace_root,
        timeout_seconds=timeout_seconds,
        api_env=VIDEO_ANALYSIS_API_ENV,
        operation='video analysis',
        task_module='analysis',
        action='get_video_analysis_status',
        error_type=VideoAnalysisError,
    )


def get_video_processing_status(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
) -> tuple[str, dict[str, Any]]:
    """Query and normalize the current state of a video-processing task."""
    return _get_business_task_status(
        arguments,
        workspace_root=workspace_root,
        timeout_seconds=timeout_seconds,
        api_env=VIDEO_PROCESSING_API_ENV,
        operation='video processing',
        task_module='processing',
        action='get_video_processing_status',
        error_type=VideoProcessingError,
    )


def get_model_training_status(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
) -> tuple[str, dict[str, Any]]:
    """Query and normalize the current state of a model-training task."""
    return _get_business_task_status(
        arguments,
        workspace_root=workspace_root,
        timeout_seconds=timeout_seconds,
        api_env=MODEL_TRAINING_API_ENV,
        operation='model training',
        task_module='training',
        action='get_model_training_status',
        error_type=ModelTrainingError,
    )


def get_video_analysis_result(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
    base_url: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return the completed video-analysis result as a JSON object."""
    task_id = _require_string(arguments, 'task_id')
    _require_owned_task(workspace_root, 'analysis', task_id, VideoAnalysisError)
    endpoint = _result_endpoint(
        base_url or os.environ.get(VIDEO_ANALYSIS_API_ENV, ''),
        task_id,
    )
    payload = _get_backend_result(endpoint, timeout_seconds, expected_task_id=task_id)
    return _render_analysis_result(payload)


def get_video_processing_result(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
) -> tuple[str, dict[str, Any]]:
    """Return the public dataset manifest for a completed processing task."""
    task_id = _require_string(
        arguments,
        'task_id',
        error_type=VideoProcessingError,
    )
    _require_owned_task(workspace_root, 'processing', task_id, VideoProcessingError)
    endpoint = _result_endpoint(
        os.environ.get(VIDEO_PROCESSING_API_ENV, ''),
        task_id,
        api_env=VIDEO_PROCESSING_API_ENV,
        operation='video processing',
        error_type=VideoProcessingError,
    )
    manifest = _get_processing_backend_manifest(endpoint, timeout_seconds)
    dataset_id = str(manifest['dataset_id'])
    payload = {
        'task_id': task_id,
        'status': 'done',
        'dataset_id': dataset_id,
        'manifest': manifest,
    }
    return _render_processing_result(payload)


def get_model_training_result(
    arguments: dict[str, Any],
    *,
    workspace_root: Path,
    timeout_seconds: float,
) -> tuple[str, dict[str, Any]]:
    """Return live metadata for a completed model-training task."""
    task_id = _require_string(
        arguments,
        'task_id',
        error_type=ModelTrainingError,
    )
    _require_owned_task(workspace_root, 'training', task_id, ModelTrainingError)
    endpoint = _result_endpoint(
        os.environ.get(MODEL_TRAINING_API_ENV, ''),
        task_id,
        api_env=MODEL_TRAINING_API_ENV,
        operation='model training',
        error_type=ModelTrainingError,
    )
    metadata = _get_model_training_backend_metadata(endpoint, timeout_seconds)
    model_id = str(metadata['model_id'])
    payload = {
        'task_id': task_id,
        'status': 'done',
        'model_id': model_id,
        'metadata': metadata,
    }
    return _render_training_result(payload)


def _list_business_tasks(arguments, *, workspace_root, timeout_seconds, module, result_function):
    """List cached statuses and fetch live results only for indexed done tasks."""
    tasks = []
    for entry in read_tasks(workspace_root, module):
        task_id, status = entry['task_id'], entry['status']
        item = {
            'task_id': task_id, 'status': status,
            'is_terminal': status in {'done', 'failed'}, 'result_ready': status == 'done',
        }
        if status == 'done':
            try:
                content, _ = result_function(
                    {'task_id': task_id}, workspace_root=workspace_root, timeout_seconds=timeout_seconds)
                item['result'] = json.loads(content)
            except (RuntimeError, ValueError, OSError) as exc:
                item['error'] = str(exc)
        tasks.append(item)
    payload = {'tasks': tasks, 'task_count': len(tasks)}
    prefix = 'model' if module == 'training' else 'video'
    return json.dumps(payload, ensure_ascii=False, indent=2), {
        'action': f'list_{prefix}_{module}_tasks', 'task_count': len(tasks),
    }


def list_video_analysis_tasks(arguments: dict[str, Any], *, workspace_root: Path, timeout_seconds: float):
    return _list_business_tasks(arguments, workspace_root=workspace_root, timeout_seconds=timeout_seconds,
                                module='analysis',
                                result_function=get_video_analysis_result)


def list_video_processing_tasks(arguments: dict[str, Any], *, workspace_root: Path, timeout_seconds: float):
    return _list_business_tasks(arguments, workspace_root=workspace_root, timeout_seconds=timeout_seconds,
                                module='processing',
                                result_function=get_video_processing_result)


def list_model_training_tasks(arguments: dict[str, Any], *, workspace_root: Path, timeout_seconds: float):
    return _list_business_tasks(arguments, workspace_root=workspace_root, timeout_seconds=timeout_seconds,
                                module='training',
                                result_function=get_model_training_result)
