"""Resolve public Pagora share cards without retaining upstream content."""

import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import requests


WEB_ORIGIN = 'https://pagora.jyonn.space'
WEB_ORIGINS = frozenset((WEB_ORIGIN, 'https://pagora.6-79.cn'))
API_ORIGIN = 'https://api.pagora.jyonn.space'
UUID_PATTERN = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I | re.ASCII)
COVER_PALETTES = ('sage', 'ochre', 'blue', 'rose', 'ink')
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class ShareReference:
    origin: str
    kind: str
    identity: str
    share_id: str | None


def share_reference(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        origin = f'{url.scheme}://{url.hostname}'
        if (origin not in WEB_ORIGINS or url.path not in ('', '/')
                or url.port not in (None, 443) or url.username is not None or url.password is not None):
            return None
        query = parse_qs(url.query, keep_blank_values=True, max_num_fields=64)
    except ValueError:
        return None
    kind = 'excerpt' if 'excerpt' in query else 'book'
    identity = query.get(kind, [''])[0]
    share_id = query['share'][0] if kind == 'book' and 'share' in query else None
    if not UUID_PATTERN.fullmatch(identity) or (share_id is not None and not UUID_PATTERN.fullmatch(share_id)):
        return None
    return ShareReference(origin, kind, identity.lower(), share_id.lower() if share_id else None)


def preview(url):
    reference = share_reference(url)
    if reference is None:
        return None
    query = {reference.kind: reference.identity}
    if reference.share_id:
        query['share'] = reference.share_id
    path = '/?' + urlencode(query)
    return dict(url=reference.origin + path, title='Pagora', description='', image_url='', favicon_url='', site_name='Pagora',
                provider_data={'provider': f'pagora_{reference.kind}', 'canonical_url': WEB_ORIGIN + path})


def _object(value):
    return value if isinstance(value, dict) else {}


def _text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ''


def _image(value, *, cover=False):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return ''
    try:
        address = urljoin(API_ORIGIN, value) if cover else value
        url = urlsplit(address)
        if (url.scheme != 'https' or not url.hostname or url.port not in (None, 443)
                or url.username is not None or url.password is not None):
            return ''
        if cover and url.hostname != 'api.pagora.jyonn.space':
            return ''
        return address
    except ValueError:
        return ''


def _source(location):
    location = _object(location)
    identity, chapter, start = location.get('book'), location.get('chapter'), location.get('start')
    if (isinstance(identity, str) and UUID_PATTERN.fullmatch(identity)
            and all(type(value) is int and 0 <= value < 2**53 for value in (chapter, start))):
        return f'{WEB_ORIGIN}/read/{identity.lower()}/?{urlencode(dict(c=chapter, at=start))}'
    return ''


def read(url):
    reference = share_reference(url)
    if reference is None:
        return {'status': 'error'}
    kind, identity = reference.kind, reference.identity
    path = f'/api/{kind}s/{identity}/'
    if reference.share_id:
        path += f'shares/{reference.share_id}/'
    with requests.get(API_ORIGIN + path,
                      headers={'Accept': 'application/json'}, timeout=(3, 5),
                      allow_redirects=False, stream=True) as response:
        if response.status_code in (404, 410):
            return {'status': 'gone'}
        if response.status_code != 200 or 'application/json' not in response.headers.get('Content-Type', '').lower():
            raise ValueError('Pagora share unavailable')
        body = bytearray()
        for chunk in response.iter_content(chunk_size=16384):
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError('Pagora response too large')
        data = _object(json.loads(body))

    book = _object(data.get('book'))
    title, author = _text(book.get('title'), 255), _text(book.get('author'), 120)
    if not title:
        raise ValueError('Pagora share has no book title')
    if kind == 'book':
        if str(book.get('id', '')).lower() != identity:
            raise ValueError('Pagora share resolved to a different book')
        cover = book.get('cover')
        return dict(status='ready', kind=kind, title=title, author=author,
                    description=_text(book.get('description'), 600), cover_url=_image(book.get('coverUrl'), cover=True),
                    palette=cover if cover in COVER_PALETTES else 'sage')
    quote = _text(data.get('quote'), 1600)
    if not quote:
        raise ValueError('Pagora excerpt is empty')
    reader = _object(data.get('reader'))
    return dict(status='ready', kind=kind, title=title, author=author, quote=quote,
                reader_name=_text(reader.get('name'), 120), reader_avatar=_image(reader.get('avatar')),
                source_url=_source(data.get('location')))
