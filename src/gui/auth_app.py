"""Authenticated public GUI, routing every request to a user-owned AgentState."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import mimetypes
import os
from urllib.parse import unquote, urlsplit

from fastapi import FastAPI, HTTPException, Request, Query
from typing import Literal

from .api_errors import install_error_handlers, error_response
from ..user_access import user_can_http, user_capabilities
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.requests import Request as ScopeRequest

from ..auth_runtime import AuthenticationError, AuthStore
from ..user_workspace import contained, initialize_user
from ..upload_catalog import create_upload, record_upload, resolve_uploaded_video
from ..user_agent import user_prompt, user_tools, user_runtime_config


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


def create_authenticated_app(template, auth_store=None):
    from .server import AgentState, create_user_app, mount_gui_assets
    store = auth_store or AuthStore(template.cwd)
    root = store.workspace
    ledger = store.usage_ledger()
    app = FastAPI(title='Harness API', version='0.1.0', swagger_ui_parameters={
        'filter': True, 'docExpansion': 'none', 'displayRequestDuration': True,
        'persistAuthorization': False,
    })
    from .health_routes import create_health_router
    app.include_router(create_health_router())
    user_apps = {}
    app.state.user_apps = user_apps
    app.state.auth_store = store
    mount_gui_assets(app)

    def user_app(user):
        user_id = user['user_id']
        if user_id not in user_apps:
            workspace = initialize_user(root, user_id)
            ledger.import_sessions(user_id, workspace / 'sessions')
            settings = {key: getattr(template, key) for key in inspect.signature(AgentState).parameters}
            settings.update(cwd=workspace, session_directory=workspace / 'sessions',
                            allow_shell=False, allow_write=False, disable_claude_md_discovery=True,
                            additional_working_directories=(), custom_system_prompt=None,
                            append_system_prompt=None, override_system_prompt=user_prompt(root, workspace))
            state = AgentState(**settings)
            state.agent.runtime_config = user_runtime_config(state.agent.runtime_config, workspace)
            state.agent.tool_registry = user_tools()
            from ..agent_tools import build_tool_context
            state.agent.tool_context = build_tool_context(state.agent.runtime_config, tool_registry=state.agent.tool_registry)
            state.agent.authenticated_user_id = user_id
            state.agent.usage_ledger = ledger
            inner = create_user_app(state)
            inner.state.agent_state = state
            user_apps[user_id] = inner
        return user_apps[user_id]

    @app.post('/api/auth/login')
    async def login(body: LoginRequest, request: Request):
        try:
            payload = await asyncio.to_thread(store.login, body.username, body.password)
        except AuthenticationError as exc:
            raise HTTPException(401, str(exc)) from exc
        response = JSONResponse(payload)
        response.set_cookie('harness_session', payload['access_token'], httponly=True,
                            secure=request.url.scheme == 'https', samesite='strict', max_age=43200)
        return response

    @app.get('/api/capabilities')
    async def capabilities():
        return user_capabilities()

    @app.get('/api/usage/requests')
    async def usage_requests(request: Request, limit: int = Query(20, ge=1, le=100),
                             offset: int = Query(0, ge=0), session_id: str | None = None,
                             status: Literal['in_progress', 'confirmed', 'unresolved'] | None = None):
        user_id = request.scope['auth_user']['user_id']
        await asyncio.to_thread(ledger.import_sessions, user_id, root / 'users' / user_id / 'sessions')
        return await asyncio.to_thread(ledger.requests, user_id,
                                       limit=limit, offset=offset, session_id=session_id, status=status)

    @app.get('/api/usage')
    async def usage(request: Request):
        return await asyncio.to_thread(store.usage_summary, request.scope['auth_user']['user_id'])

    @app.get('/api/auth/me')
    async def me(request: Request):
        return request.scope['auth_user']

    @app.post('/api/auth/logout')
    async def logout(request: Request):
        store.logout(request.scope['auth_token'])
        response = JSONResponse({'logged_out': True})
        response.delete_cookie('harness_session')
        return response

    @app.get('/api/uploads/video')
    async def uploaded_video(request: Request, path: str = Query(min_length=1, max_length=1024)):
        workspace = initialize_user(root, request.scope['auth_user']['user_id'])
        try:
            video, _ = await asyncio.to_thread(resolve_uploaded_video, workspace, path)
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, 'Uploaded video not found') from None
        media_type = mimetypes.guess_type(video.name)[0] or 'application/octet-stream'
        if not media_type.startswith('video/'):
            media_type = 'application/octet-stream'
        return FileResponse(video, media_type=media_type,
                            headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})

    @app.post('/api/uploads')
    async def upload(request: Request):
        user = request.scope['auth_user']
        workspace = initialize_user(root, user['user_id'])
        filename = unquote(request.headers.get('x-filename', ''))
        if not filename or filename in {'.', '..'} or any(c in filename for c in ('/', '\\', '\x00')):
            raise HTTPException(400, 'X-Filename must be a filename without directories')
        if len(filename.encode()) > 180:
            raise HTTPException(400, 'filename is too long')
        path, output, record = create_upload(workspace, filename)
        complete = False
        size = 0
        digest = hashlib.sha256()
        try:
            with output:
                os.chmod(path, 0o600)
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > int(os.environ.get('HARNESS_MAX_UPLOAD_BYTES', 2 * 1024**3)):
                        raise HTTPException(413, 'upload exceeds HARNESS_MAX_UPLOAD_BYTES')
                    output.write(chunk)
                    digest.update(chunk)
            if size == 0:
                raise HTTPException(400, 'empty upload')
            record.update(sha256=digest.hexdigest(), size_bytes=size)
            publication = asyncio.create_task(asyncio.to_thread(record_upload, workspace, record))
            try:
                record, reused = await asyncio.shield(publication)
            except asyncio.CancelledError:
                # A worker cannot be cancelled mid-publication. Wait before
                # cleanup so we never remove a newly catalogued original file.
                record, reused = await publication
                complete = not reused
                raise
            complete = not reused
        finally:
            if not complete:
                path.unlink(missing_ok=True)
        return {**record, 'video_ref': {'type': 'upload_file', 'path': record['path']},
                'size_bytes': size, 'reused': reused}

    class Dispatch:
        async def __call__(self, scope, receive, send):
            path = scope.get('path', '')
            if path.startswith('/api/'):
                if scope['method'] == 'DELETE':
                    from ..session_lifecycle import session_path
                    try:
                        session_path(root / 'users' / scope['auth_user']['user_id'] / 'sessions', '_scope_check')
                    except (OSError, ValueError):
                        return await error_response(403, 'unsafe user session directory')(scope, receive, send)
                    await asyncio.to_thread(store.usage_summary, scope['auth_user']['user_id'])
                target = user_app(scope['auth_user'])
            else:
                return await error_response(404, 'Not Found')(scope, receive, send)
            await target(scope, receive, send)

    app.mount('/', Dispatch())

    class AuthenticationMiddleware:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope['type'] != 'http':
                return await self.app(scope, receive, send)
            request = ScopeRequest(scope)
            path = scope['path']
            if path == '/health' and not user_can_http(scope['method'], path):
                return await error_response(403, '此接口不可用。', code='feature_unavailable')(scope, receive, send)
            if path.startswith('/api/'):
                origin = request.headers.get('origin')
                if origin and urlsplit(origin).netloc != request.url.netloc:
                    return await error_response(403, 'cross-origin request rejected', code='cross_origin_rejected')(scope, receive, send)
                if path != '/api/auth/login':
                    authorization = request.headers.get('authorization', '')
                    token = authorization[7:] if authorization.startswith('Bearer ') else request.cookies.get('harness_session', '')
                    try:
                        scope['auth_user'] = store.authenticate(token)
                        scope['auth_token'] = token
                    except AuthenticationError:
                        return await error_response(401, '登录已失效或未登录，请重新登录。')(scope, receive, send)
                if not user_can_http(scope['method'], path):
                    return await error_response(403, '此接口不可用。', code='feature_unavailable')(scope, receive, send)
            await self.app(scope, receive, send)

    app.add_middleware(AuthenticationMiddleware)
    install_error_handlers(app)
    from .openapi_docs import install_public_openapi
    install_public_openapi(app, lambda: create_user_app(template))
    return app
