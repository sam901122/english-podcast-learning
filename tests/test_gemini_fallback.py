import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from google import genai
from scripts.update_podcast import GeminiClient, GeminiAttemptsExhausted, decide_study_words, error_details


class GeminiFallbackTests(unittest.TestCase):
    def setUp(self):
        self.free, self.paid = Mock(), Mock()
        factory = patch('google.genai.Client', side_effect=[self.free, self.paid])
        factory.start()
        self.addCleanup(factory.stop)
        sleeper = patch('scripts.update_podcast.time.sleep')
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        self.output = io.StringIO()
        redirect = redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.client = GeminiClient('test-free-secret', 'test-paid-secret')
        self.ok = SimpleNamespace(output_text='{"ok": true}')

    def generate(self):
        return self.client.generate_json(prompt='private prompt', schema={})

    def test_free_success(self):
        self.free.interactions.create.return_value = self.ok
        self.assertEqual(self.generate(), {'ok': True})
        self.free.interactions.create.assert_called_once()
        self.paid.interactions.create.assert_not_called()
        self.sleep.assert_not_called()

    def test_free_recovers_on_third_attempt(self):
        self.free.interactions.create.side_effect = [RuntimeError('429'), RuntimeError('503'), self.ok]
        self.assertEqual(self.generate(), {'ok': True})
        self.assertEqual(self.free.interactions.create.call_count, 3)
        self.paid.interactions.create.assert_not_called()
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(30,), (30,)])

    def test_paid_recovers_on_third_attempt(self):
        self.free.interactions.create.side_effect = RuntimeError('429')
        self.paid.interactions.create.side_effect = [TimeoutError(), RuntimeError('503'), self.ok]
        self.assertEqual(self.generate(), {'ok': True})
        self.assertEqual(self.free.interactions.create.call_count, 3)
        self.assertEqual(self.paid.interactions.create.call_count, 3)
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(30,)] * 4)

    def test_exhaustion_and_redacted_diagnostics(self):
        self.free.interactions.create.side_effect = RuntimeError('429 test-free-secret')
        self.paid.interactions.create.side_effect = RuntimeError('503 test-paid-secret')
        with self.assertRaisesRegex(RuntimeError, 'stopping the pipeline') as caught:
            self.generate()
        self.assertIsNotNone(caught.exception.__cause__)
        self.assertEqual(self.free.interactions.create.call_count, 3)
        self.assertEqual(self.paid.interactions.create.call_count, 3)
        self.assertEqual(self.sleep.call_count, 4)
        logs = self.output.getvalue()
        for private in ('test-free-secret', 'test-paid-secret', 'private prompt'):
            self.assertNotIn(private, logs)
        events = [json.loads(line) for line in logs.splitlines()]
        self.assertEqual(sum(item['event'] == 'attempt_failed' for item in events), 6)
        self.assertEqual(sum(item['event'] == 'fallback_to_paid' for item in events), 1)

    def test_invalid_responses_use_same_budget(self):
        self.free.interactions.create.side_effect = [SimpleNamespace(output_text=''),
            SimpleNamespace(output_text='bad json'), RuntimeError('400 invalid request')]
        self.paid.interactions.create.return_value = self.ok
        self.assertEqual(self.generate(), {'ok': True})
        self.assertEqual(self.free.interactions.create.call_count, 3)

    def test_without_paid_stops_after_three(self):
        self.client._paid_client = None
        self.free.interactions.create.side_effect = TimeoutError('timed out')
        with self.assertRaisesRegex(RuntimeError, '3 free attempts'):
            self.generate()
        self.assertEqual(self.sleep.call_count, 2)
        self.paid.interactions.create.assert_not_called()

    def test_word_form_enrichment_cannot_swallow_exhausted_attempts(self):
        self.free.interactions.create.side_effect = RuntimeError('429')
        self.paid.interactions.create.side_effect = RuntimeError('503')
        item = {'word': 'testing', 'kkPhonetic': '/test/', 'partOfSpeech': 'verb',
                'meaningZh': 'test', 'example': 'testing'}
        with self.assertRaises(GeminiAttemptsExhausted):
            decide_study_words(self.client, [item])

    def test_transcription_reuploads_and_cleans_up(self):
        self.free.interactions.create.side_effect = RuntimeError('429')
        self.paid.interactions.create.return_value = SimpleNamespace(output_text='Transcript')
        self.assertEqual(self.client.transcribe(Path('episode.mp3')), 'Transcript')
        self.assertEqual(self.free.files.upload.call_count, 3)
        self.assertEqual(self.free.files.delete.call_count, 3)
        self.paid.files.upload.assert_called_once()
        self.paid.files.delete.assert_called_once()

    def test_cleanup_failure_does_not_retry_success(self):
        self.free.interactions.create.return_value = SimpleNamespace(output_text='Transcript')
        self.free.files.delete.side_effect = RuntimeError('503')
        self.assertEqual(self.client.transcribe(Path('episode.mp3')), 'Transcript')
        self.free.interactions.create.assert_called_once()
        self.sleep.assert_not_called()

    def test_error_metadata(self):
        error = RuntimeError('quota exceeded')
        error.response = httpx.Response(429, headers={'retry-after': '63275', 'x-request-id': 'req-123'})
        details = error_details(error)
        self.assertEqual(details['status'], 429)
        self.assertEqual(details['retry_after'], '63275')
        self.assertEqual(details['request_id'], 'req-123')


class SDKTransportTests(unittest.TestCase):
    def test_sdk_cannot_sleep_or_retry_huge_retry_after(self):
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(429, headers={'retry-after': '63275'}, json={
                'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED', 'message': 'quota exceeded'}})
        real_client = genai.Client
        def create_client(**kwargs):
            kwargs['http_options'].client_args = {'transport': httpx.MockTransport(respond)}
            return real_client(**kwargs)
        with patch('google.genai.Client', side_effect=create_client), \
                patch('time.sleep', side_effect=AssertionError('SDK must not sleep')), \
                redirect_stdout(io.StringIO()):
            client = GeminiClient('fake-key')
            try:
                for operation in (
                    lambda: client._free_client.interactions.create(model='gemini-3.6-flash', input='test'),
                    lambda: client._free_client.files.get(name='files/test'),
                ):
                    before = len(requests)
                    with self.assertRaises(Exception) as caught:
                        operation()
                    self.assertNotIsInstance(caught.exception, AssertionError)
                    self.assertEqual(error_details(caught.exception)['status'], 429)
                    self.assertEqual(error_details(caught.exception)['retry_after'], '63275')
                    self.assertEqual(len(requests) - before, 1)
                    self.assertEqual(requests[-1].extensions['timeout']['read'], 180)
            finally:
                client._free_client.close()


if __name__ == '__main__':
    unittest.main()
