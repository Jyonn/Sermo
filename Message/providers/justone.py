"""JustOneAPI adapter. Credentials and upstream error URLs never leave this module."""
import os
import re
import time
from urllib.parse import urlparse, parse_qs

import requests


class JustOneProvider:
    VERSION = 2
    SHORT = frozenset(('v.douyin.com', 'xhslink.com', 'www.xhslink.com', 'xhslink.cn', 'www.xhslink.cn'))
    DY = frozenset(('douyin.com', 'www.douyin.com', 'v.douyin.com', 'iesdouyin.com', 'www.iesdouyin.com'))
    XHS = frozenset(('xiaohongshu.com', 'www.xiaohongshu.com', 'xhslink.com', 'www.xhslink.com', 'xhslink.cn', 'www.xhslink.cn'))

    @classmethod
    def supports(cls, url):
        return urlparse(url).hostname in cls.DY | cls.XHS

    @staticmethod
    def request(path, **params):
        token = os.environ.get('JUSTONEAPI_TOKEN', '')
        if not token:
            raise ValueError('social_provider_unconfigured')
        try:
            video_lookup = path == 'xiaohongshu/get-note-detail/v6'
            for attempt in range(2):
                response = requests.get('https://api.justoneapi.com/api/' + path,
                                        params={'token': token, **params}, timeout=(5, 35 if video_lookup else 65))
                response.raise_for_status()
                body = response.json()
                # 301 in the provider's JSON explicitly requests a retry.
                if attempt or not video_lookup or not isinstance(body, dict) or body.get('code') != 301:
                    break
                time.sleep(0.6)
            if not isinstance(body, dict) or body.get('code') != 0:
                raise ValueError('social_provider_failed')
            return body['data']
        except (requests.RequestException, KeyError, TypeError):
            raise ValueError('social_provider_failed') from None

    @staticmethod
    def media(url):
        if not isinstance(url, str):
            return ''
        try:
            p = urlparse(url)
            if p.port not in (443, 80, None) or p.username is not None or len(p.path) <= 1:
                return ''
        except ValueError:
            return ''
        domains = ('douyinvod.com', 'douyincdn.com', 'bytecdn.cn', 'snssdk.com', 'amemv.com', 'zjcdn.com', 'douyinpic.com', 'byteimg.com', 'xhscdn.com', 'rednotecdn.com', 'xhsimg.com')
        if p.scheme in ('http', 'https') and any((p.hostname or '') == d or (p.hostname or '').endswith('.' + d) for d in domains):
            return p._replace(scheme='https', netloc=p.hostname).geturl()
        return ''

    @classmethod
    def _expand(cls, url, platform):
        parsed = urlparse(url)
        if parsed.hostname not in cls.SHORT:
            return url
        # Only ask the official short-link host for its first redirect. Never
        # follow a user-supplied destination or fetch the note's HTML.
        if re.fullmatch(r'/(?:[ao]/)?[\w-]+/?', parsed.path, re.ASCII):
            try:
                with requests.get(f'https://{parsed.hostname}{parsed.path}', stream=True,
                                  timeout=(3, 5), allow_redirects=False) as response:
                    dest = response.headers.get('Location', '')
                    host = urlparse(dest).hostname
                    if response.is_redirect and host in (cls.DY if platform == 'douyin' else cls.XHS):
                        if cls._identifier(dest, platform == 'douyin'):
                            return dest
            except (requests.RequestException, ValueError):
                pass
        data = cls.request(platform + '/share-url-transfer/v1', shareUrl=url)
        return data.get('redirect_url', '') if isinstance(data, dict) else ''

    @classmethod
    def _identifier(cls, url, dy):
        p = urlparse(url)
        if p.scheme not in ('http', 'https') or p.username is not None or p.hostname not in (cls.DY if dy else cls.XHS):
            raise ValueError('social_invalid_redirect')
        if dy:
            match = re.search(r'/(?:video|note|slides)/(\d{15,22})(?:/|$)', p.path, re.ASCII)
            modal = parse_qs(p.query).get('modal_id', [''])[0]
            return match[1] if match else modal if re.fullmatch('[0-9]{15,22}', modal) else ''
        match = re.search(r'/(?:explore|discovery/item|user/profile/[a-f0-9]{24})/([a-f0-9]{24})(?:/|$)', p.path, re.I)
        return match[1].lower() if match else ''

    @classmethod
    def _rednote(cls, ident, video_hint):
        # V1 usually wraps notes in groups and may return only the video cover.
        # V6 is video-only and returns a flat array. Never pick a related note.
        metadata = {}
        for version in ((6, 1) if video_hint else (1, 6)):
            try:
                data = cls.request(f'xiaohongshu/get-note-detail/v{version}', noteId=ident)
            except ValueError:
                if version == 1 and not metadata:
                    raise
                continue
            for group in data if isinstance(data, list) else [data]:
                if not isinstance(group, dict):
                    continue
                for note in group.get('note_list') or [group]:
                    if not isinstance(note, dict) or note.get('id') != ident:
                        continue
                    metadata = {**metadata, **note}
                    if note.get('type') != 'video' or cls._video(note, False)[0]:
                        return metadata
            if not metadata and version == 1:
                break
        return metadata

    @classmethod
    def _first_media(cls, urls):
        return next((valid for url in urls if (valid := cls.media(url))), '')

    @classmethod
    def _video(cls, note, dy):
        video = note.get('video_info_v2') or note.get('video') or {}
        info = video.get('media') or {}
        streams = info.get('stream') or {}
        candidates = video.get('bit_rate') if dy else [*(streams.get('h264') or []), *(streams.get('h265') or [])]
        for stream in candidates or []:
            if not isinstance(stream, dict) or (dy and (stream.get('is_h265') or stream.get('is_bytevc1'))):
                continue
            urls = ((stream.get('play_addr') or {}).get('url_list') or []) if dy else [
                stream.get('master_url'), *(stream.get('backup_urls') or []),
            ]
            url = cls._first_media(urls)
            if url:
                return url, stream
        if dy:
            return cls._first_media((video.get('play_addr') or {}).get('url_list') or []), {}
        for variant in video.get('url_info_list') or []:
            if isinstance(variant, dict) and (url := cls.media(variant.get('url'))):
                return url, variant
        return cls.media(video.get('url')), {}

    @classmethod
    def parse(cls, url):
        dy = urlparse(url).hostname in cls.DY
        platform = 'douyin' if dy else 'xiaohongshu'
        url = cls._expand(url, platform)
        ident = cls._identifier(url, dy)
        if not ident:
            raise ValueError('social_invalid_id')
        if dy:
            data = cls.request('douyin/get-video-detail/v2', videoId=ident)
            note = data.get('aweme_detail') if isinstance(data, dict) else None
            if not note or str(note.get('aweme_id')) != ident:
                raise ValueError('social_content_unavailable')
        else:
            note = cls._rednote(ident, 'video' in parse_qs(urlparse(url).query).get('type', []))
            if not note:
                raise ValueError('social_content_unavailable')
        author = note.get('author' if dy else 'user') or {}
        video = note.get('video_info_v2') or note.get('video') or {}
        raw_images = note.get('images' if dy else 'images_list') or []
        images = []
        for item in raw_images:
            if not isinstance(item, dict):
                continue
            levels = item.get('url_multi_level') or {}
            urls = (item.get('url_list') or []) if dy else [
                item.get('url'), item.get('url_size_large'), levels.get('high'), item.get('original'), levels.get('medium')]
            if not dy:
                # Prefer an available browser-friendly rendition over HEIF.
                urls.sort(key=lambda u: bool(re.search(r'hei[cf]', str(u), re.I)))
            image = cls._first_media(urls)
            if image:
                images.append(image)
        is_video = not raw_images if dy else note.get('type') == 'video'
        poster = video.get('image') or {}
        cover = cls._first_media((video.get('cover') or {}).get('url_list') or []) if dy else cls._first_media(
            [poster.get('thumbnail'), poster.get('first_frame'), video.get('thumbnail'), video.get('first_frame')])
        title = str(note.get('item_title' if dy else 'title') or note.get('desc') or '')[:255]
        media = dict(provider=platform + ('_video' if is_video else '_gallery'), title=title,
                     author=str(author.get('nickname') or author.get('name') or '')[:120],
                     description=str(note.get('desc') or '')[:1000],
                     canonical_url=f'https://www.douyin.com/{"video" if is_video else "note"}/{ident}' if dy else f'https://www.xiaohongshu.com/explore/{ident}',
                     cover_url=cover or (images[0] if images else ''), adapter='justone', adapter_version=cls.VERSION)
        media['video_id' if dy else 'note_id'] = ident
        if is_video:
            video_url, stream = cls._video(note, dy)
            details = (video.get('media') or {}).get('video') or {}
            first = raw_images[0] if raw_images and isinstance(raw_images[0], dict) else {}
            media.update(video_url=video_url, width=stream.get('width') or details.get('width') or video.get('width') or first.get('width', 0),
                         height=stream.get('height') or details.get('height') or video.get('height') or first.get('height', 0),
                         duration_ms=stream.get('duration') or video.get('duration') or int(details.get('duration') or 0) * 1000)
        else:
            if not images:
                raise ValueError('social_content_unavailable')
            media['images'] = images[:100]
        return dict(url=media['canonical_url'], title=title, description=media['description'] or media['author'],
                    image_url=media['cover_url'], site_name='抖音' if dy else '小红书', favicon_url='', provider_data=media)
