import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase
from requests import Timeout

from Message.models import LinkPreview
from Message.providers import pagora
from Space.models import Space
from User.models import User
from utils.auth import get_login_token


BOOK = 'c4fa217a-f4b1-4b5e-a749-8473b2fe7c43'
EXCERPT = '85c821cc-1593-44aa-80ea-1f6a67a2374d'
BOOK_SHARE = '124427f7-2f58-41a9-856e-366c4ea4f813'
MIRROR = 'https://pagora.6-79.cn'
BOOK_URL = f'{pagora.WEB_ORIGIN}/?book={BOOK}'
EXCERPT_URL = f'{pagora.WEB_ORIGIN}/?excerpt={EXCERPT}'


def upstream(get, status, data=None):
    response = MagicMock(status_code=status, headers={'Content-Type': 'application/json'})
    response.iter_content.return_value = [json.dumps(data).encode()]
    get.return_value.__enter__.return_value = response


class PagoraProviderTests(SimpleTestCase):
    def test_share_origin_and_excerpt_priority(self):
        reference = pagora.share_reference(f'{BOOK_URL}&excerpt={EXCERPT.upper()}')
        self.assertEqual((reference.kind, reference.identity), ('excerpt', EXCERPT))
        self.assertIsNone(pagora.share_reference(f'{BOOK_URL}&excerpt='))
        for url in (BOOK_URL.replace('https:', 'http:'), BOOK_URL.replace('.space', '.space.example'),
                    BOOK_URL.replace('/?', '/read?'), BOOK_URL.replace('/?', ':8443/?'),
                    BOOK_URL.replace('https://', 'https://user@'), f'{pagora.WEB_ORIGIN}/?book=invalid',
                    f'{MIRROR}.example/?book={BOOK}', f'{MIRROR}/?book={BOOK}&share='):
            self.assertIsNone(pagora.share_reference(url))

    def test_mirror_reference_keeps_destination_and_canonical_preview_identity(self):
        for path, provider in ((f'/?book={BOOK}', 'book'), (f'/?excerpt={EXCERPT}', 'excerpt'),
                               (f'/?book={BOOK}&share={BOOK_SHARE}', 'book')):
            data = pagora.preview(MIRROR + path + '&source=feed')
            self.assertEqual(data['url'], MIRROR + path)
            self.assertEqual(data['provider_data'], {
                'provider': f'pagora_{provider}', 'canonical_url': pagora.WEB_ORIGIN + path,
            })

    @patch('Message.providers.pagora.requests.get')
    def test_book_share_id_uses_share_endpoint_and_respects_revocation(self, get):
        url = f'{MIRROR}/?book={BOOK}&share={BOOK_SHARE}'
        upstream(get, 200, {'book': {'id': BOOK, 'title': '测试书名'}})
        self.assertEqual(pagora.read(url)['title'], '测试书名')
        self.assertEqual(get.call_args.args[0], f'{pagora.API_ORIGIN}/api/books/{BOOK}/shares/{BOOK_SHARE}/')
        upstream(get, 404)
        self.assertEqual(pagora.read(url), {'status': 'gone'})
        self.assertEqual(get.call_count, 2)

    @patch('Message.providers.pagora.requests.get')
    def test_reads_allowlisted_book_fields_from_fixed_api(self, get):
        upstream(get, 200, {'book': {'id': BOOK, 'title': '测试书名', 'author': '作者', 'description': '简介',
                                    'cover': 'blue', 'coverUrl': f'/api/books/{BOOK}/images/cover.webp/'},
                            'chapters': ['internal reading data']})
        data = pagora.read(BOOK_URL)
        self.assertEqual(data, {'status': 'ready', 'kind': 'book', 'title': '测试书名', 'author': '作者',
                                'description': '简介', 'palette': 'blue',
                                'cover_url': f'{pagora.API_ORIGIN}/api/books/{BOOK}/images/cover.webp/'})
        get.assert_called_once_with(f'{pagora.API_ORIGIN}/api/books/{BOOK}/',
                                    headers={'Accept': 'application/json'}, timeout=(3, 5),
                                    allow_redirects=False, stream=True)

    @patch('Message.providers.pagora.requests.get')
    def test_excerpt_read_respects_location_and_revocation(self, get):
        quote = '风吹过。\n纸页翻动。'
        data = {'book': {'title': '测试书名'}, 'reader': {'name': '小读者', 'avatar': 'javascript:bad'},
                'quote': quote, 'location': {'book': BOOK, 'chapter': 0, 'start': 128}}
        upstream(get, 200, data)
        first = pagora.read(EXCERPT_URL)
        self.assertEqual(first['quote'], quote)
        self.assertEqual(first['reader_avatar'], '')
        self.assertEqual(first['source_url'], f'{pagora.WEB_ORIGIN}/read/{BOOK}/?c=0&at=128')
        upstream(get, 200, {**data, 'location': None})
        self.assertEqual(pagora.read(EXCERPT_URL)['source_url'], '')
        upstream(get, 404)
        self.assertEqual(pagora.read(EXCERPT_URL), {'status': 'gone'})
        self.assertEqual(get.call_count, 3)


class PagoraPreviewTests(TestCase):
    @patch('Message.providers.pagora.requests.get')
    def test_chat_and_square_metadata_store_the_reference_only(self, get):
        preview = LinkPreview.queue_for_text(f'看这一段 {EXCERPT_URL}')
        self.assertEqual(preview.id, LinkPreview.queue_for_text(EXCERPT_URL + '&source=feed').id)
        self.assertEqual(preview.jsonl()['status'], 'ready')
        self.assertEqual(preview.provider_data, {'provider': 'pagora_excerpt', 'canonical_url': EXCERPT_URL})
        self.assertEqual(LinkPreview.fetch_preview_data(EXCERPT_URL)['description'], '')
        mirror_url = f'{MIRROR}/?excerpt={EXCERPT}'
        mirror = LinkPreview.queue_for_text(f'看这一段 {mirror_url}')
        self.assertEqual(mirror.jsonl()['url'], mirror_url)
        self.assertEqual(mirror.jsonl()['status'], 'ready')
        self.assertEqual(mirror.provider_data, preview.provider_data)
        get.assert_not_called()

    @patch('Message.providers.pagora.requests.get', side_effect=Timeout)
    def test_load_error_can_be_retried_without_persisting_quote(self, get):
        space = Space.objects.create(name='Pagora test', slug='pagora-test', email='pagora@example.test')
        user = User.create(space, 'Reader')
        endpoint = '/messages/pagora-preview'
        self.client.post(endpoint, {'text': EXCERPT_URL}, content_type='application/json')
        get.assert_not_called()
        headers = {'HTTP_AUTHORIZATION': 'Bearer ' + get_login_token(user)['auth']}
        response = self.client.post(endpoint, {'text': EXCERPT_URL}, content_type='application/json', **headers)
        self.assertEqual(response.json()['body'], {'status': 'error'})
        self.assertIn('no-store', response['Cache-Control'])
        get.side_effect = None
        upstream(get, 200, {'book': {'title': '测试书名'}, 'quote': '可以重试。', 'location': None})
        response = self.client.post(endpoint, {'text': EXCERPT_URL}, content_type='application/json', **headers)
        self.assertEqual(response.json()['body']['quote'], '可以重试。')
        self.assertFalse(LinkPreview.objects.exists())
