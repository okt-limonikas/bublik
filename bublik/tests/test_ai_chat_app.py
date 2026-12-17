# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, mock

import fakeredis
import fakeredis.aioredis
from starlette.requests import Request

from bublik.ai import run_store
from bublik.ai.app import _join_chat, _run_chat
from bublik.ai.config import resolve_provider_headers
from bublik.ai.types import Provider


class AiChatAppValidationTest(IsolatedAsyncioTestCase):
    @mock.patch('bublik.ai.app.get_raw_ai_config')
    @mock.patch('bublik.ai.app.resolve_user', new_callable=mock.AsyncMock)
    async def test_malformed_thread_id_is_rejected_before_agent_construction(
        self,
        resolve_user,
        get_raw_ai_config,
    ):
        resolve_user.return_value = SimpleNamespace(id=1)
        request = Request(
            {
                'type': 'http',
                'method': 'POST',
                'path': '/api/v2/chat',
                'query_string': b'provider=provider&model=model&thread=not-a-uuid',
                'headers': [],
            }
        )

        response = await _run_chat(request)

        self.assertEqual(response.status_code, 422)
        self.assertIn(b'must be a UUID', response.body)
        get_raw_ai_config.assert_not_called()


THREAD = '11111111-2222-3333-4444-555555555555'
OTHER_THREAD = '99999999-2222-3333-4444-555555555555'


def _request(method, query, headers=None):
    return Request(
        {
            'type': 'http',
            'method': method,
            'path': '/api/v2/chat',
            'query_string': query.encode(),
            'headers': [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        }
    )


class FollowRunTest(IsolatedAsyncioTestCase):
    """A run that is going, or just ended, can be read again by its owner."""

    def setUp(self):
        server = fakeredis.FakeServer()
        run_store._aredis = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
        run_store._sredis = fakeredis.FakeRedis(server=server, decode_responses=True)
        patcher = mock.patch('bublik.ai.app.resolve_user', new_callable=mock.AsyncMock)
        self.resolve_user = patcher.start()
        self.resolve_user.return_value = SimpleNamespace(id=7)
        self.addCleanup(patcher.stop)

    def tearDown(self):
        run_store._aredis = None
        run_store._sredis = None

    async def _finished_run(self, run_id='run1', thread_id=THREAD, user_id=7):
        """A finished run of three events; returns their offsets."""
        await run_store.register_run(run_id, thread_id, user_id)
        for name in ('first', 'second', 'third'):
            await run_store.append_event(run_id, f'data: {name}\n\n')
        await run_store.finish_run(run_id, 'finished')
        entries = await run_store.read(run_id, '0', 1)
        return [entry_id for entry_id, fields in entries if run_store.DATA_FIELD in fields]

    @staticmethod
    async def _events(response):
        return [chunk async for chunk in response.body_iterator]

    def _retry(self, last_event_id, run_id='run1', thread_id=THREAD):
        """The run request as a client sends it again after losing the stream."""
        headers = {'Last-Event-ID': last_event_id}
        if run_id is not None:
            headers['X-Run-Id'] = run_id
        return _request('POST', f'provider=p&model=m&thread={thread_id}', headers)

    def _join(self, query, headers=None):
        return _request('GET', f'provider=p&model=m&{query}', headers)

    @mock.patch('bublik.ai.app.spawn_run')
    @mock.patch('bublik.ai.app.get_raw_ai_config')
    async def test_retried_request_continues_its_run_instead_of_starting_one(
        self, get_raw_ai_config, spawn_run
    ):
        first, second, third = await self._finished_run()

        response = await _run_chat(self._retry(first))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, 'text/event-stream')
        self.assertEqual(
            await self._events(response),
            [f'id: {second}\ndata: second\n\n', f'id: {third}\ndata: third\n\n'],
        )
        # No model was resolved and no agent built, let alone run.
        get_raw_ai_config.assert_not_called()
        spawn_run.assert_not_called()

    async def test_retried_request_reads_only_its_own_run(self):
        first, _second, _third = await self._finished_run()
        await self._finished_run('theirs', OTHER_THREAD, user_id=8)

        cases = {
            "another user's run": self._retry(first, run_id='theirs', thread_id=OTHER_THREAD),
            'a run of another thread': self._retry(first, run_id='theirs'),
            'an unknown run': self._retry(first, run_id='nope'),
            'no run named': self._retry(first, run_id=None),
        }
        for name, request in cases.items():
            with self.subTest(name):
                response = await _run_chat(request)
                self.assertEqual(response.status_code, 404)

    async def test_retried_request_with_a_malformed_offset_is_rejected(self):
        await self._finished_run()

        for offset in ('$', '0-0; DROP', 'abc'):
            with self.subTest(offset):
                response = await _run_chat(self._retry(offset))
                self.assertEqual(response.status_code, 422)

    async def test_join_streams_the_run_from_its_first_event(self):
        first, second, third = await self._finished_run()

        response = await _join_chat(self._join(f'thread={THREAD}&offset=-1&runId=run1'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, 'text/event-stream')
        self.assertEqual(
            await self._events(response),
            [
                f'id: {first}\ndata: first\n\n',
                f'id: {second}\ndata: second\n\n',
                f'id: {third}\ndata: third\n\n',
            ],
        )

    async def test_join_continues_after_the_last_event_seen(self):
        _first, second, third = await self._finished_run()

        response = await _join_chat(
            self._join(f'thread={THREAD}&offset=-1&runId=run1', {'Last-Event-ID': second})
        )

        self.assertEqual(await self._events(response), [f'id: {third}\ndata: third\n\n'])

    async def test_join_reads_only_the_users_own_run(self):
        await self._finished_run()
        await self._finished_run('theirs', OTHER_THREAD, user_id=8)

        cases = {
            "another user's run": f'thread={OTHER_THREAD}&runId=theirs',
            'a run of another thread': f'thread={THREAD}&runId=theirs',
            'an unknown run': f'thread={THREAD}&runId=nope',
        }
        for name, query in cases.items():
            with self.subTest(name):
                response = await _join_chat(self._join(query))
                self.assertEqual(response.status_code, 404)

    async def test_join_needs_a_thread_and_a_run(self):
        for query in (f'thread={THREAD}', 'runId=run1', ''):
            with self.subTest(query):
                response = await _join_chat(self._join(query))
                self.assertEqual(response.status_code, 422)

    async def test_join_needs_a_signed_in_user(self):
        await self._finished_run()
        self.resolve_user.return_value = None

        response = await _join_chat(self._join(f'thread={THREAD}&runId=run1'))

        self.assertEqual(response.status_code, 401)


class RunModelSettingsTest(IsolatedAsyncioTestCase):
    """`_run_chat` merges provider model settings with the resolved headers."""

    def _provider(self, **kwargs):
        return Provider(
            id='opencode-go',
            type='openai',
            api_url='https://opencode.ai/zen/v1',
            **kwargs,
        )

    def _build(self, provider, thread_id='11111111-2222-3333-4444-555555555555'):
        """The settings `_run_chat` would hand to the run for this provider."""
        headers = resolve_provider_headers(provider, thread_id)
        settings = dict(provider.model_settings)
        if headers:
            settings['extra_headers'] = headers
        return settings or None

    async def test_settings_and_headers_are_combined(self):
        provider = self._provider(
            headers={'x-opencode-session': '${thread_id}'},
            model_settings={'openai_continuous_usage_stats': True},
        )
        settings = self._build(provider)
        self.assertTrue(settings['openai_continuous_usage_stats'])
        self.assertEqual(
            settings['extra_headers'],
            {'x-opencode-session': '11111111-2222-3333-4444-555555555555'},
        )

    async def test_settings_cannot_clobber_the_routing_headers(self):
        # extra_headers is applied last: a config author setting it in
        # model_settings must not drop the session header the gateway needs.
        provider = self._provider(
            headers={'x-opencode-session': '${thread_id}'},
            model_settings={'extra_headers': {'x-opencode-session': 'spoofed'}},
        )
        self.assertEqual(
            self._build(provider)['extra_headers'],
            {'x-opencode-session': '11111111-2222-3333-4444-555555555555'},
        )

    async def test_headers_may_override_the_derived_auth_header(self):
        # The other direction of the guard above, and intentional: `api_key`
        # can only express one auth scheme per provider type, so a gateway that
        # wants another one has nowhere else to put it. `extra_headers` is
        # merged over the SDK's own Authorization header, which is the point.
        provider = self._provider(headers={'Authorization': 'Basic ZGVtbzpzM2tyZXQ='})
        self.assertEqual(
            self._build(provider)['extra_headers'],
            {'Authorization': 'Basic ZGVtbzpzM2tyZXQ='},
        )

    async def test_no_settings_and_no_headers_is_none(self):
        self.assertIsNone(self._build(self._provider()))
