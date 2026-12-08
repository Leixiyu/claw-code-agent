"""User-owned video previews and structured chat attachments (no live APIs)."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.auth_runtime import AuthStore
from src.agent_types import AssistantTurn
from src.gui.server import AgentState, create_app
from src.user_workspace import initialize_user


class VideoAttachmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'workspace'
        self.root.mkdir()
        self.store = AuthStore(self.root)
        self.alice = self.store.create_user('alice', 'test-password')
        self.bob = self.store.create_user('bob', 'test-password')
        self.headers = {'Authorization': 'Bearer ' + self.store.login('alice', 'test-password')['access_token']}
        state = AgentState(cwd=self.root, model='test', base_url='http://model.invalid', api_key='unused',
                           allow_shell=False, allow_write=False, session_directory=self.root / 'sessions')
        self.app = create_app(state, auth_store=self.store)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        uploaded = self.client.post('/api/uploads', headers={**self.headers, 'X-Filename': 'demo.mp4'}, content=b'fixture-video')
        self.assertEqual(uploaded.status_code, 200)
        self.path = uploaded.json()['video_ref']['path']
        self.client.get('/api/state', headers=self.headers)
        self.agent = self.app.state.user_apps[self.alice['user_id']].state.agent_state.agent

    def test_preview_requires_owner_and_rejects_paths_outside_catalog(self):
        response = self.client.get('/api/uploads/video', params={'path': self.path}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'fixture-video')
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        self.assertEqual(self.client.get('/api/uploads/video', params={'path': self.path}).status_code, 401)
        bob_headers = {'Authorization': 'Bearer ' + self.store.login('bob', 'test-password')['access_token']}
        for bad, headers in [(self.path, bob_headers), ('../CLAUDE.md', self.headers), ('/etc/passwd', self.headers)]:
            self.assertEqual(self.client.get('/api/uploads/video', params={'path': bad}, headers=headers).status_code, 404)

    def test_attachments_reach_model_but_history_keeps_text_and_cards_separate(self):
        captured = []
        def complete(messages, *args, **kwargs):
            captured.extend(messages)
            return AssistantTurn('已收到视频', finish_reason='stop')
        with patch.object(self.agent.client, 'complete', side_effect=complete):
            response = self.client.post('/api/chat', headers=self.headers, json={
                'prompt': '请标注', 'video_attachments': [{'path': self.path}, {'path': self.path}],
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(self.path, captured[-1]['content'])
        self.assertNotIn('metadata', captured[-1])
        sid = response.json()['session_id']
        history = self.client.get(f'/api/sessions/{sid}', headers=self.headers).json()
        user = next(message for message in history['messages'] if message.get('metadata', {}).get('gui_video_attachments'))
        self.assertEqual(user['metadata']['gui_display_content'], '请标注')
        self.assertEqual(user['metadata']['gui_video_attachments'], [{'name': 'demo.mp4', 'path': self.path}])
        self.assertEqual(self.agent.user_message_metadata, {})
        with patch.object(self.agent.client, 'complete', return_value=AssistantTurn('好的', finish_reason='stop')):
            plain = self.client.post('/api/chat', headers=self.headers, json={'prompt': '继续', 'resume_session_id': sid})
        self.assertEqual(plain.status_code, 200, plain.text)
        latest = [item for item in plain.json()['transcript'] if item['role'] == 'user'][-1]
        self.assertNotIn('gui_video_attachments', latest['metadata'])

    def test_attachment_only_stream_and_missing_file(self):
        with patch.object(self.agent.client, 'complete', return_value=AssistantTurn('希望怎样处理？', finish_reason='stop')):
            response = self.client.post('/api/chat/stream', headers=self.headers,
                                        json={'video_attachments': [{'path': self.path}]})
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(events[-1]['type'], 'result', response.text)
        entry = next(item for item in events[-1]['data']['transcript'] if item.get('metadata', {}).get('gui_video_attachments'))
        self.assertEqual(entry['metadata']['gui_display_content'], '')
        (initialize_user(self.root, self.alice['user_id']) / self.path).unlink()
        self.assertEqual(self.client.get('/api/uploads/video', params={'path': self.path}, headers=self.headers).status_code, 404)
        with patch.object(self.agent, 'run') as run:
            response = self.client.post('/api/chat', headers=self.headers,
                                        json={'prompt': '标注', 'video_attachments': [{'path': self.path}]})
            self.assertEqual(response.status_code, 404)
            run.assert_not_called()
        self.assertEqual(self.agent.user_message_metadata, {})

    def test_empty_messages_slash_commands_and_foreign_uploads_are_rejected(self):
        for payload, status in [
            ({'prompt': ' '}, 400),
            ({'prompt': '/help', 'video_attachments': [{'path': self.path}]}, 400),
            ({'prompt': '标注', 'video_attachments': [{'path': '../other-user/uploads/a.mp4'}]}, 404),
        ]:
            with patch.object(self.agent, 'run') as run:
                response = self.client.post('/api/chat', headers=self.headers, json=payload)
                self.assertEqual(response.status_code, status, response.text)
                run.assert_not_called()
        self.assertEqual(self.agent.user_message_metadata, {})
