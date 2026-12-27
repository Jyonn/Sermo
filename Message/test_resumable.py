import base64
import json
from unittest.mock import patch

from django.test import SimpleTestCase
from utils.qiniu import build_upload_token, resume_message_key, validate_message_media_key


class ResumableTests(SimpleTestCase):
    def test_retry_scoped_to_file_action_and_owner(self):
        def key(user=1, intent='id', digest='a'*64, size=20000000):
            return resume_message_key('file', 'notes.pdf', 'application/pdf', user, intent, digest, size)

        self.assertEqual(key(), key())
        self.assertEqual(key(), validate_message_media_key('file', key()))
        self.assertEqual(len({key(), key(2), key(intent='second'), key(digest='b'*64), key(size=10)}), 5)
        self.assertIsNone(key(intent=None))
        self.assertIsNone(key(digest='invalid'))

    @patch('utils.qiniu._required_config', return_value='test')
    def test_resume_token_never_overwrites(self, _config):
        token = build_upload_token('key', max_file_size=20, insert_only=True)
        policy = json.loads(base64.urlsafe_b64decode(token.split(':')[-1] + '==='))
        self.assertEqual(policy['scope'], 'test:key')
        self.assertEqual(policy['insertOnly'], 1)
        self.assertEqual(policy['fsizeLimit'], 20)
