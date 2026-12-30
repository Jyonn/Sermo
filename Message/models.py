import datetime
import hashlib
import json
import ipaddress
import os
import re
import socket
import threading
import uuid
from zoneinfo import ZoneInfo
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

import requests
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import Max, Min, Q
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _, override

from smartdjango import models, Choice

from Chat.models import Chat, ChatMember, ChatMemberRoleChoice, ChatMemberStatusChoice, ChatPurposeChoice, SubmissionMemberRoleChoice, SubmissionStatusChoice
from Message.providers.douyin import DouyinProvider
from Message.providers.xiaohongshu import XiaohongshuProvider
from Message.providers.music import MusicProvider
from Message.providers.stillfolio import StillfolioProvider
from Message.providers import pagora
from Message.providers import pocklo
from Message.providers.monifa import MonifaProvider
from Message.providers.drop import DropProvider
from Message.providers.justone import JustOneProvider
from Message.preview_queue import platform_slot, submit_preview
from Message.validators import MessageErrors, MessageValidator
from User.models import User, UserEmojiUsage
from User.validators import UserErrors
from utils import function
from utils.qiniu import sign_private_download_url, avatar_uri_for_key, build_message_image_thumbnail_uri, build_message_video_thumbnail_uri, validate_message_media_key


def generate_media_blob_slug():
    return uuid.uuid4().hex


class MessageTypeChoice(Choice):
    TEXT = 0
    IMAGE = 1
    FILE = 2
    SYSTEM = 3
    VIDEO = 4
    AUDIO = 5
    LOCATION = 6
    MAP_ACCESS = 7
    STATEMENT = 8
    STICKER = 9
    FORWARD_BUNDLE = 10
    ACTIVITY = 11
    OFFICIAL_NOTICE = 12
    SUBMISSION_INVITE = 13
    VOICE_CALL = 14
    PROFILE = 15
    RESEARCH_TASK = 16
    RESEARCH_COMMENT = 17
    RESEARCH_REPLY = 18
    FLASH_IMAGE = 19
    CHRONELLE_INVITE = 20
    WEATHER_CITY_REQUEST = 21


class MessageEventTypeChoice(Choice):
    CREATED = 0
    HIDDEN = 1
    RECALLED = 2
    RESTORED = 3
    RELEASED = 4
    UPDATED = 5


class LinkPreviewStatusChoice(Choice):
    PENDING = 0
    READY = 1
    FAILED = 2


class AudioTranscriptStatusChoice(Choice):
    PROCESSING = 0
    READY = 1
    FAILED = 2


class LinkPreviewHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title_parts = []
        self.meta = {}
        self.icons = []

    def handle_starttag(self, tag, attrs):
        attr_map = {key.lower(): value for key, value in attrs if key and value}
        if tag.lower() == 'title':
            self.in_title = True
        if tag.lower() == 'meta':
            key = (attr_map.get('property') or attr_map.get('name') or '').strip().lower()
            content = (attr_map.get('content') or '').strip()
            if key and content:
                self.meta[key] = content
        if tag.lower() == 'link':
            rel = (attr_map.get('rel') or '').lower()
            href = (attr_map.get('href') or '').strip()
            if href and 'icon' in rel:
                self.icons.append({
                    'href': href,
                    'rel': rel,
                    'sizes': (attr_map.get('sizes') or '').lower(),
                })

    def handle_endtag(self, tag):
        if tag.lower() == 'title':
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self):
        return ' '.join(''.join(self.title_parts).split())

    @staticmethod
    def _icon_score(icon):
        dimensions = re.findall(r'(\d+)x(\d+)', icon.get('sizes') or '')
        largest_area = max((int(width) * int(height) for width, height in dimensions), default=0)
        touch_priority = 1_000_000 if 'apple-touch-icon' in (icon.get('rel') or '') else 0
        return touch_priority + largest_area

    @property
    def best_icon(self):
        if not self.icons:
            return ''
        return max(self.icons, key=self._icon_score)['href']


class SocialParseUsage(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    week = models.DateField()
    count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        unique_together = [('user', 'week')]


class OriginalVideoView(models.Model):
    """One metered playback session, independent of HTTP range requests."""
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    week = models.DateField()
    session_id = models.UUIDField()
    asset = models.ForeignKey('MediaAsset', on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('user', 'week', 'session_id')]


class LinkPreview(models.Model):
    URL_RE = re.compile(r'https?://[^\s<>"\'，。！？、；：）】》]+', re.IGNORECASE)
    HTTP_CHARSET_RE = re.compile(r'charset=["\']?([^;"\']+)', re.IGNORECASE)
    HTML_CHARSET_RE = re.compile(br'<meta[^>]+charset=["\']?\s*([a-zA-Z0-9._-]+)', re.IGNORECASE)
    TRAILING_PUNCTUATION = '.,;:!?)]}，。！？、；：）】》'
    MOJIBAKE_MARKERS = ('ï¼', 'ï½', 'ã€', 'Ã', 'Â')
    RETRYABLE_ERROR_MARKERS = ('already consumed',)
    NETEASE_HOSTS = frozenset(('163cn.tv', 'music.163.com', 'y.music.163.com'))
    NETEASE_REDUX_MARKER = 'window.REDUX_STATE = '
    USER_AGENT = (
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/138.0.0.0 Safari/537.36'
    )
    BROWSER_HEADERS = {
        'User-Agent': USER_AGENT,
        'Accept': (
            'text/html,application/xhtml+xml,application/xml;q=0.9,'
            'image/avif,image/webp,image/apng,*/*;q=0.8'
        ),
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache',
        'Sec-CH-UA': '"Not)A;Brand";v="8", "Chromium";v="138", "Google Chrome";v="138"',
        'Sec-CH-UA-Mobile': '?0',
        'Sec-CH-UA-Platform': '"macOS"',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-User': '?1',
        'Upgrade-Insecure-Requests': '1',
    }
    MAX_HTML_BYTES = 256 * 1024
    MAX_REDIRECTS = 3
    READY_TTL = datetime.timedelta(days=7)
    FAILED_TTL = datetime.timedelta(hours=1)
    SOCIAL_PARSE_TTL = datetime.timedelta(minutes=5)
    SOCIAL_PARSE_MARKER = 'social_parsing'
    _FETCHING_IDS = set()
    _FETCHING_LOCK = threading.Lock()

    url = models.URLField(max_length=2048)
    url_hash = models.CharField(max_length=64, unique=True, db_index=True)
    status = models.IntegerField(choices=LinkPreviewStatusChoice.to_choices(), default=LinkPreviewStatusChoice.PENDING, db_index=True)
    title = models.CharField(max_length=255, blank=True, default='')
    description = models.TextField(blank=True, default='')
    image_url = models.URLField(max_length=2048, blank=True, default='')
    site_name = models.CharField(max_length=120, blank=True, default='')
    favicon_url = models.URLField(max_length=2048, blank=True, default='')
    provider_data = models.JSONField(default=dict, blank=True)
    error = models.CharField(max_length=255, blank=True, default='')
    fetched_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def hash_url(cls, url: str):
        return hashlib.sha256(url.encode('utf-8')).hexdigest()

    @classmethod
    def extract_first_url(cls, text: str):
        match = cls.URL_RE.search(text or '')
        if not match:
            return None
        raw_url = match.group(0).rstrip(cls.TRAILING_PUNCTUATION)
        return cls.normalize_public_url(raw_url)

    @classmethod
    def letter_preview(cls, url):
        # Friend-only data belongs exclusively to the authenticated reader.
        if not re.fullmatch(
            r'https://(?:frienden|sermo)\.(?:jyonn\.space|6-79\.cn)/app/menu\?letter='
            r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', url or '',
        ):
            return None
        return dict(url=url, title='年末来信', site_name='Frienden', provider_data={'provider': 'annual-letter'})

    @classmethod
    def normalize_public_url(cls, url: str):
        reference = cls.letter_preview(url) or pagora.preview(url)
        if reference:
            return reference['url']
        parsed = urlparse((url or '').strip())
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            return None
        if parsed.username or parsed.password:
            return None
        hostname = parsed.hostname
        if not hostname:
            return None
        song_id = cls._netease_song_id_from_url(url)
        if hostname.lower() in cls.NETEASE_HOSTS and song_id:
            parsed = urlparse(f'https://y.music.163.com/m/song?id={song_id}')
            hostname = parsed.hostname
        cls._require_public_host(hostname)
        normalized = parsed if MonifaProvider.token(url) else parsed._replace(fragment='')
        return urlunparse(normalized)

    @classmethod
    def _netease_song_id_from_url(cls, url: str):
        parsed = urlparse((url or '').strip())
        hostname = (parsed.hostname or '').lower()
        if hostname not in cls.NETEASE_HOSTS:
            return None
        candidates = []
        if re.fullmatch(r'/(?:m/)?song/?', parsed.path):
            candidates.append(parse_qs(parsed.query).get('id', [''])[0])
        if parsed.fragment:
            fragment = urlparse(parsed.fragment)
            if re.fullmatch(r'/(?:m/)?song/?', fragment.path):
                candidates.append(parse_qs(fragment.query).get('id', [''])[0])
        return next((value for value in candidates if str(value).isdigit()), None)

    @classmethod
    def _netease_music_data(cls, current_url: str, html: str):
        song_id = cls._netease_song_id_from_url(current_url)
        if not song_id or cls.NETEASE_REDUX_MARKER not in html:
            return {}
        payload = html.split(cls.NETEASE_REDUX_MARKER, 1)[1].lstrip()
        try:
            redux_state, _ = json.JSONDecoder().raw_decode(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        song = redux_state.get('Song') if isinstance(redux_state, dict) else None
        if not isinstance(song, dict) or str(song.get('id') or '') != song_id:
            return {}

        artists = [
            cls._clean_text(artist.get('name') or '', 120)
            for artist in song.get('ar') or []
            if isinstance(artist, dict) and artist.get('name')
        ]
        album = song.get('al') if isinstance(song.get('al'), dict) else {}
        cover_url = str(album.get('picUrl') or '').replace('http://', 'https://', 1)
        canonical_url = f'https://music.163.com/#/song?id={song_id}'
        music = {
            'provider': 'netease_music',
            'song_id': int(song_id),
            'title': cls._clean_text(song.get('name') or '', 255),
            'artists': artists,
            'album': cls._clean_text(album.get('name') or '', 255),
            'cover_url': cover_url,
            'duration_ms': max(0, int(song.get('dt') or 0)),
            'audio_url': f'https://music.163.com/song/media/outer/url?id={song_id}.mp3',
            'canonical_url': canonical_url,
            'lyrics': {},
        }

        lyrics_url = f'https://music.163.com/api/song/lyric?id={song_id}&lv=-1&kv=-1&tv=-1'
        try:
            cls.normalize_public_url(lyrics_url)
            response = requests.get(
                lyrics_url,
                headers={**cls.BROWSER_HEADERS, 'Accept': 'application/json,text/plain,*/*'},
                timeout=(3, 5),
            )
            if response.status_code < 400:
                lyric_data = response.json()
                if not isinstance(lyric_data, dict):
                    return music
                for source, target in (
                    ('lrc', 'original'),
                    ('tlyric', 'translation'),
                    ('romalrc', 'romanization'),
                    ('klyric', 'word'),
                    ('yrc', 'yrc'),
                ):
                    value = lyric_data.get(source)
                    if isinstance(value, dict) and isinstance(value.get('lyric'), str):
                        music['lyrics'][target] = value['lyric'][:100_000]
        except (requests.RequestException, ValueError, TypeError, json.JSONDecodeError):
            pass
        return music

    @staticmethod
    def _require_public_host(hostname: str):
        normalized = hostname.strip().strip('.').lower()
        if normalized in ('localhost',):
            raise ValueError('private host')

        try:
            infos = socket.getaddrinfo(normalized, None)
        except socket.gaierror as err:
            raise ValueError('host not resolved') from err

        for info in infos:
            address = info[4][0]
            ip = ipaddress.ip_address(address)
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                raise ValueError('private host')

    @classmethod
    def _clean_text(cls, value: str, limit: int):
        return ' '.join((value or '').split())[:limit]

    @classmethod
    def _safe_absolute_url(cls, base_url: str, value: str):
        if not value:
            return ''
        try:
            return cls.normalize_public_url(urljoin(base_url, value)) or ''
        except ValueError:
            return ''

    @classmethod
    def _decode_html(cls, raw_html: bytes, response):
        candidates = []
        content_type = response.headers.get('Content-Type') or ''
        header_match = cls.HTTP_CHARSET_RE.search(content_type)
        if header_match:
            candidates.append(header_match.group(1).strip())

        meta_match = cls.HTML_CHARSET_RE.search(raw_html[:4096])
        if meta_match:
            candidates.append(meta_match.group(1).decode('ascii', errors='ignore'))

        candidates.extend(['utf-8', response.encoding, 'gb18030', 'gbk', 'big5'])
        seen = set()
        for encoding in candidates:
            normalized = (encoding or '').strip()
            if not normalized or normalized.lower() in seen:
                continue
            seen.add(normalized.lower())
            try:
                return raw_html.decode(normalized)
            except (LookupError, UnicodeDecodeError):
                continue
        return raw_html.decode('utf-8', errors='replace')

    @classmethod
    def _looks_mojibake(cls, *values):
        combined = ' '.join(str(value or '') for value in values)
        return any(marker in combined for marker in cls.MOJIBAKE_MARKERS)

    @classmethod
    def _is_retryable_error(cls, error: str):
        normalized = (error or '').lower()
        return any(marker in normalized for marker in cls.RETRYABLE_ERROR_MARKERS)

    @classmethod
    def _is_expired(cls, preview, now=None):
        if JustOneProvider.supports(preview.url):
            return False  # Metadata is durable; media failures require explicit consent.
        if preview.status == LinkPreviewStatusChoice.READY:
            provider_data = preview.provider_data or {}
            provider = provider_data.get('provider')
            if provider in ('pocklo_share', 'pocklo_music'):
                ttl = datetime.timedelta(minutes=5)
            elif provider == 'stillfolio_collection':
                ttl = datetime.timedelta(minutes=5 if provider_data.get('images') else 1)
            else:
                ttl = datetime.timedelta(minutes=15) if provider in ('douyin_video', 'xiaohongshu_video') else datetime.timedelta(hours=1) if provider == 'douyin_gallery' else datetime.timedelta(minutes=30) if str(provider or '').endswith('_music') else cls.READY_TTL
        elif preview.status == LinkPreviewStatusChoice.FAILED:
            retry_social = (
                DouyinProvider.supports(preview.url) and 'douyin provider could not resolve' in (preview.error or '')
            ) or (
                XiaohongshuProvider.supports(preview.url) and 'xiaohongshu login redirect' in (preview.error or '')
            )
            ttl = datetime.timedelta(minutes=1) if retry_social or StillfolioProvider.token(preview.url) or pocklo.share_token(preview.url) else datetime.timedelta(minutes=5) if DouyinProvider.supports(preview.url) else cls.FAILED_TTL
        else:
            return False
        return preview.fetched_at is None or preview.fetched_at <= (now or timezone.now()) - ttl

    @staticmethod
    def _douyin_preview_data(data):
        return dict(
            url=data['canonical_url'],
            title=data['title'] or ('抖音图文' if data['provider'] == 'douyin_gallery' else '抖音视频'),
            description=data.get('author', ''),
            image_url=data['cover_url'],
            site_name='抖音',
            favicon_url='',
            provider_data=data,
        )

    @classmethod
    def fetch_preview_data(cls, url: str):
        current_url = cls.normalize_public_url(url)
        if not current_url:
            raise ValueError('invalid url')
        requested_url = current_url
        pagora_reference = pagora.preview(current_url)
        if pagora_reference:
            return pagora_reference
        drop = DropProvider.preview(current_url)
        if drop:
            return drop
        monifa = MonifaProvider.preview(current_url)
        if monifa:
            return monifa
        pocklo_token = pocklo.share_token(current_url)
        if pocklo_token:
            return pocklo.preview(pocklo_token)

        if JustOneProvider.supports(current_url):
            return JustOneProvider.parse(current_url)

        if StillfolioProvider.token(current_url):
            data = StillfolioProvider.parse(current_url)
            return dict(
                url=data['canonical_url'], title=data['title'],
                description=data['description'] or data['author'],
                image_url=data['cover_url'], site_name='留幅 Stillfolio',
                favicon_url='', provider_data=data,
            )

        if urlparse(current_url).hostname == StillfolioProvider.HOST:
            return dict(
                url=current_url, title='留幅 Stillfolio', description='',
                image_url='', site_name='留幅 Stillfolio', favicon_url='', provider_data={},
            )

        response = None
        for _ in range(cls.MAX_REDIRECTS + 1):
            cls.normalize_public_url(current_url)
            headers = dict(cls.BROWSER_HEADERS)
            response = requests.get(
                current_url,
                headers=headers,
                timeout=(3, 5),
                allow_redirects=False,
                stream=True,
            )
            if 300 <= response.status_code < 400 and response.headers.get('Location'):
                current_url = urljoin(current_url, response.headers['Location'])
                response.close()
                continue
            break

        if response is None:
            raise ValueError('empty response')
        if XiaohongshuProvider.supports(requested_url) and urlparse(current_url).path == '/login':
            response.close()
            raise ValueError('xiaohongshu login redirect')
        content_type = (response.headers.get('Content-Type') or '').lower()
        unsupported_content = content_type and 'text/html' not in content_type and 'application/xhtml+xml' not in content_type
        if response.status_code >= 400:
            raise ValueError(f'http {response.status_code}')

        if unsupported_content:
            raise ValueError('unsupported content type')

        max_html_bytes = 2 * 1024 * 1024 if XiaohongshuProvider.supports(current_url) else cls.MAX_HTML_BYTES
        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=8192):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total >= max_html_bytes:
                break
        response.close()

        html = cls._decode_html(b''.join(chunks), response)
        parser = LinkPreviewHTMLParser()
        parser.feed(html)

        title = parser.meta.get('og:title') or parser.meta.get('twitter:title') or parser.title
        description = parser.meta.get('og:description') or parser.meta.get('description') or parser.meta.get('twitter:description')
        image_url = parser.meta.get('og:image') or parser.meta.get('twitter:image') or parser.best_icon
        favicon_url = parser.best_icon
        parsed = urlparse(current_url)
        site_name = parser.meta.get('og:site_name') or parsed.hostname or ''
        provider_data = cls._netease_music_data(current_url, html)
        if not provider_data and MusicProvider.supports(current_url):
            provider_data = MusicProvider.parse(current_url, html)
        if not provider_data and requested_url != current_url and MusicProvider.supports(requested_url):
            provider_data = MusicProvider.parse(requested_url, html)
        if provider_data:
            title = provider_data['title'] or title
            description = ' / '.join(provider_data.get('artists') or []) or provider_data.get('description') or provider_data.get('author') or description
            image_url = provider_data['cover_url'] or image_url
            site_name = {
                'netease_music': '网易云音乐', 'qq_music': 'QQ音乐', 'kugou_music': '酷狗音乐',
                'qishui_music': '汽水音乐', 'apple_music': 'Apple Music', 'kuwo_music': '酷我音乐',
                'xiaohongshu_gallery': '小红书', 'xiaohongshu_video': '小红书',
            }.get(provider_data['provider'], site_name)
            current_url = provider_data['canonical_url']

        return dict(
            url=current_url,
            title=cls._clean_text(title or site_name or current_url, 255),
            description=cls._clean_text(description or '', 500),
            image_url=cls._safe_absolute_url(current_url, image_url),
            site_name=cls._clean_text(site_name, 120),
            favicon_url=cls._safe_absolute_url(current_url, favicon_url),
            provider_data=provider_data,
        )

    @classmethod
    def queue_for_text(cls, text: str, requester=None, initial=False):
        try:
            url = cls.extract_first_url(text)
        except ValueError:
            return None
        if not url:
            return None

        reference = cls.letter_preview(url) or pagora.preview(url)
        if reference:
            preview, _ = cls.objects.get_or_create(
                url_hash=cls.hash_url(url),
                defaults={**reference, 'status': LinkPreviewStatusChoice.READY, 'fetched_at': timezone.now()},
            )
            return preview

        preview = cls.objects.filter(url_hash=cls.hash_url(url)).first()
        created = False
        if preview is None:
            # Short-link caches retain their original hash after canonical resolution.
            match = cls.URL_RE.search(text or '')
            original = match.group(0).rstrip(cls.TRAILING_PUNCTUATION) if match else url
            preview = cls.objects.filter(status=LinkPreviewStatusChoice.READY).filter(
                Q(url=url) | Q(url=original) | Q(provider_data__canonical_url=url) | Q(provider_data__canonical_url=original),
            ).first()
        if preview is None:
            preview, created = cls.objects.get_or_create(
                url_hash=cls.hash_url(url),
                defaults={'url': url, 'status': LinkPreviewStatusChoice.PENDING},
            )
        if JustOneProvider.supports(url):
            if initial and requester and preview.fetched_at is None and preview.status != LinkPreviewStatusChoice.READY:
                from Message.social_quota import configured, eligibility
                if configured() and not eligibility(requester):
                    claim = preview.claim_social_parse(initial=True)
                    if claim:
                        transaction.on_commit(
                            lambda: cls.fetch_async(preview.id, requester_id=requester.id, initial=True, social_claim=claim),
                            robust=True,
                        )
            return preview
        if (
            XiaohongshuProvider.supports(url)
            and urlparse(url).path != '/login'
            and urlparse(preview.url).path == '/login'
            and preview.url != url
        ):
            preview.url = url
            preview.status = LinkPreviewStatusChoice.PENDING
            preview.provider_data = {}
            preview.error = ''
            preview.save(update_fields=['url', 'status', 'provider_data', 'error', 'updated_at'])
        force_refresh = cls._is_expired(preview)
        preview_hostname = (urlparse(preview.url).hostname or '').lower()
        if (
            preview.status == LinkPreviewStatusChoice.READY
            and (preview_hostname in cls.NETEASE_HOSTS | DouyinProvider.HOSTS | MusicProvider.HOSTS | XiaohongshuProvider.HOSTS
                 or StillfolioProvider.token(preview.url) or pocklo.share_token(preview.url))
            and not preview.provider_data
        ):
            preview.status = LinkPreviewStatusChoice.PENDING
            preview.error = ''
            preview.save(update_fields=['status', 'error', 'updated_at'])
        if preview.status == LinkPreviewStatusChoice.READY and cls._looks_mojibake(preview.title, preview.description, preview.site_name):
            preview.status = LinkPreviewStatusChoice.PENDING
            preview.title = ''
            preview.description = ''
            preview.site_name = ''
            preview.image_url = ''
            preview.favicon_url = ''
            preview.error = ''
            preview.save(update_fields=['status', 'title', 'description', 'site_name', 'image_url', 'favicon_url', 'error', 'updated_at'])
        if preview.status == LinkPreviewStatusChoice.FAILED and cls._is_retryable_error(preview.error):
            preview.status = LinkPreviewStatusChoice.PENDING
            preview.error = ''
            preview.save(update_fields=['status', 'error', 'updated_at'])
        if created or preview.status == LinkPreviewStatusChoice.PENDING or force_refresh:
            transaction.on_commit(
                lambda preview_id=preview.id, force=force_refresh: cls.fetch_async(preview_id, force=force),
            )
        return preview

    @property
    def parse_revision(self):
        return str(int(self.updated_at.timestamp() * 1_000_000)) if self.updated_at else ''

    def schedule_social_refresh(self, requester, revision):
        from Message.social_quota import configured, eligibility
        if revision and revision != self.parse_revision:
            return
        error = eligibility(requester) if configured() else 'provider_unavailable'
        if error:
            self._social_error = error
            return
        claim = self.claim_social_parse()
        if claim:
            transaction.on_commit(
                lambda: type(self).fetch_async(self.pk, force=True, requester_id=requester.pk, social_claim=claim),
                robust=True,
            )

    def claim_social_parse(self, *, initial=False):
        now = timezone.now()
        claim = f'{self.SOCIAL_PARSE_MARKER}:{uuid.uuid4().hex}'
        candidates = type(self).objects.filter(pk=self.pk, updated_at=self.updated_at).exclude(
            error__startswith=self.SOCIAL_PARSE_MARKER, updated_at__gt=now - self.SOCIAL_PARSE_TTL,
        )
        if initial:
            candidates = candidates.filter(fetched_at__isnull=True).exclude(status=LinkPreviewStatusChoice.READY)
        if not candidates.update(error=claim, updated_at=now):
            self.refresh_from_db()
            return None
        self.error, self.updated_at = claim, now
        return claim

    @classmethod
    def fetch_async(cls, preview_id: int, force=False, requester_id=None, initial=False, social_claim=None):
        with cls._FETCHING_LOCK:
            if preview_id in cls._FETCHING_IDS and not social_claim:
                return
            cls._FETCHING_IDS.add(preview_id)
        try:
            url = cls.objects.filter(id=preview_id).values_list('url', flat=True).first()
            if url is None:
                with cls._FETCHING_LOCK:
                    cls._FETCHING_IDS.discard(preview_id)
                return
            submit_preview(url, cls.fetch_and_update, preview_id, force, requester_id, initial, social_claim)
        except Exception:
            with cls._FETCHING_LOCK:
                cls._FETCHING_IDS.discard(preview_id)
            if social_claim:
                cls.objects.filter(pk=preview_id, error=social_claim).update(error='', updated_at=timezone.now())
            raise

    @classmethod
    def refresh_now(cls, preview_id: int, force=False, requester_id=None, confirmed=False, initial=False, social_claim=None):
        preview = cls.objects.get(id=preview_id)
        if (
            preview.status != LinkPreviewStatusChoice.PENDING
            and not force
            and not cls._is_expired(preview)
        ):
            return preview, False
        social = JustOneProvider.supports(preview.url)
        if social:
            if initial and preview.fetched_at is not None:
                return preview, False
            if not initial and not (force and confirmed):
                preview._social_error = 'confirmation_required' if force else ''
                return preview, False
            if not social_claim:
                social_claim = preview.claim_social_parse(initial=initial)
                if not social_claim:
                    return preview, False
        previous_fetched_at = preview.fetched_at
        with platform_slot(preview.url):
            preview.refresh_from_db()
            current = cls.objects.filter(pk=preview_id)
            if social:
                current = current.filter(error=social_claim)
                if not current.update(updated_at=timezone.now()):
                    return preview, False
                from Message.social_quota import configured, consume
                error = ('provider_unavailable' if not configured() else
                         consume(requester_id) if requester_id else 'vip_required')
                if error:
                    current.update(error='', updated_at=timezone.now())
                    preview.refresh_from_db()
                    preview._social_error = error
                    return preview, False
            elif preview.status != LinkPreviewStatusChoice.PENDING:
                if preview.fetched_at != previous_fetched_at or not force and not cls._is_expired(preview):
                    return preview, False
            try:
                data = cls.fetch_preview_data(preview.url)
                if social:
                    from Message.social_cover import cache_cover
                    media = data['provider_data']
                    previous = preview.provider_data or {}
                    if previous.get('video_url') and not media.get('video_url') and not media.get('images'):
                        raise ValueError('social_media_unavailable')
                    for field in ('title', 'description', 'image_url'):
                        data[field] = data.get(field) or getattr(preview, field)
                    for field in ('title', 'author', 'description', 'width', 'height', 'duration_ms'):
                        if not media.get(field) and previous.get(field):
                            media[field] = previous[field]
                    key = previous.get('cover_key') or cache_cover(data.get('image_url', ''))
                    if key:
                        media['cover_key'] = key
            except Exception as err:
                updates = {'error': str(err)[:255], 'updated_at': timezone.now()}
                if social:
                    updates.update(fetched_at=timezone.now())
                if preview.status != LinkPreviewStatusChoice.READY:
                    updates.update(status=LinkPreviewStatusChoice.FAILED, fetched_at=timezone.now())
                current.update(**updates)
                preview.refresh_from_db()
                return preview, False
            updated = current.update(
                url=data['url'],
                title=data['title'],
                description=data['description'],
                image_url=data['image_url'],
                site_name=data['site_name'],
                favicon_url=data['favicon_url'],
                provider_data=data.get('provider_data') or {},
                error='',
                status=LinkPreviewStatusChoice.READY,
                fetched_at=timezone.now(),
                updated_at=timezone.now(),
            )
            preview.refresh_from_db()
            if updated and preview.record_shop_shares.filter(resolved=False).exists():
                from Activity.record_shop import resolve_shares
                resolve_shares(preview.pk)
            return preview, bool(updated)

    @classmethod
    def fetch_and_update(cls, preview_id: int, force=False, requester_id=None, initial=False, social_claim=None):
        close_old_connections()
        try:
            preview = cls.objects.get(id=preview_id)
            if preview.status == LinkPreviewStatusChoice.READY and not force:
                return
            cls.refresh_now(preview_id, force=force, requester_id=requester_id, initial=initial,
                            confirmed=bool(force and social_claim), social_claim=social_claim)
        finally:
            with cls._FETCHING_LOCK:
                cls._FETCHING_IDS.discard(preview_id)
            close_old_connections()

    def jsonl(self):
        status = {
            LinkPreviewStatusChoice.PENDING: 'pending',
            LinkPreviewStatusChoice.READY: 'ready',
            LinkPreviewStatusChoice.FAILED: 'failed',
        }.get(self.status, 'failed')
        payload = dict(
            preview_id=self.id,
            url=self.url,
            status=status,
            title=self.title,
            description=self.description,
            image_url=self.image_url,
            site_name=self.site_name,
            favicon_url=self.favicon_url,
            provider_data=self.provider_data,
            min_client_version=self.provider_data.get('min_client_version') if isinstance(self.provider_data, dict) else None,
        )
        # These live cards store only a reference, including for legacy cached web previews.
        if JustOneProvider.supports(self.url):
            from Message.social_preview import social_status
            payload.update(social_status(self, cached=self.status == LinkPreviewStatusChoice.READY, now=timezone.now()))
            if self.status == LinkPreviewStatusChoice.PENDING and not payload['parsing']:
                payload['status'] = 'failed'  # A read must not start paid work.
            key = (self.provider_data or {}).get('cover_key')
            if key:
                cover = sign_private_download_url(avatar_uri_for_key(key))
                payload['image_url'] = cover
                payload['provider_data'] = {**self.provider_data, 'cover_url': cover}
        reference = DropProvider.preview(self.url) or MonifaProvider.preview(self.url) or pagora.preview(self.url)
        if reference:
            payload.update(reference, status='ready')
        return payload


class Message(models.Model):
    VIP_RECALL_WINDOW = datetime.timedelta(days=7)

    MENTION_TOKEN_RE = re.compile(r'<@(\d+)>')
    validators = MessageValidator
    vldt = MessageValidator
    MIN_CLIENT_VERSION_BY_TYPE = {value: '2026.11.19.6' for value in (15, 16, 17, 18)}
    MIN_CLIENT_VERSION_BY_TYPE[MessageTypeChoice.FLASH_IMAGE] = '2026.11.21.1'
    MIN_CLIENT_VERSION_BY_TYPE[MessageTypeChoice.CHRONELLE_INVITE] = '2026.11.28.22'
    MEDIA_KIND_BY_TYPE = {
        MessageTypeChoice.IMAGE: 'image',
        MessageTypeChoice.FILE: 'file',
        MessageTypeChoice.VIDEO: 'video',
        MessageTypeChoice.AUDIO: 'audio',
    }
    PREVIEW_TEXT_BY_TYPE = {
        MessageTypeChoice.IMAGE: '[图片]',
        MessageTypeChoice.FLASH_IMAGE: '[闪图]',
        MessageTypeChoice.VIDEO: '[视频]',
        MessageTypeChoice.AUDIO: '[语音]',
        MessageTypeChoice.FILE: '[文件]',
        MessageTypeChoice.LOCATION: '[位置]',
        MessageTypeChoice.MAP_ACCESS: '[地图邀请]',
        MessageTypeChoice.STATEMENT: '[发言]',
        MessageTypeChoice.STICKER: '[表情包]',
        MessageTypeChoice.FORWARD_BUNDLE: '[聊天记录]',
        MessageTypeChoice.ACTIVITY: '[活动]',
        MessageTypeChoice.SUBMISSION_INVITE: '[投稿邀请]',
        MessageTypeChoice.CHRONELLE_INVITE: '[日程邀约]',
        MessageTypeChoice.PROFILE: '[个人名片]',
        MessageTypeChoice.RESEARCH_TASK: '[科研任务]',
        MessageTypeChoice.RESEARCH_COMMENT: '[科研评论]',
        MessageTypeChoice.RESEARCH_REPLY: '[科研回复]',
    }

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, db_index=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    reply_to = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='replies',
    )
    client_message_id = models.CharField(max_length=64, null=True, blank=True)
    reply_excerpt = models.JSONField(null=True, blank=True)
    submission_round = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    submission_visible_at = models.DateTimeField(null=True, blank=True, db_index=True)

    type = models.IntegerField(choices=MessageTypeChoice.to_choices())
    is_anonymous = models.BooleanField(default=False, db_default=False)
    content = models.CharField(max_length=vldt.MAX_CONTENT_LENGTH, blank=True, default='')
    appearance = models.JSONField(default=dict, blank=True)
    media_resource = models.ForeignKey(
        'MediaResource', on_delete=models.SET_NULL, null=True, blank=True, related_name='messages',
    )
    forward_bundle = models.ForeignKey(
        'ForwardBundle', on_delete=models.SET_NULL, null=True, blank=True, related_name='messages',
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_deleted = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=['chat', 'user', 'client_message_id'],
                name='message_unique_client_id',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.appearance and self.user_id and not self.is_anonymous:
            self.appearance = {
                key: value for key, value in self.user.tiny_json().items()
                if key in {'chat_bubble_style', 'avatar_frame_style', 'is_permanent_vip'}
            }
        return super().save(*args, **kwargs)

    @classmethod
    def visible_queryset(cls):
        return cls.objects.filter(is_deleted=False)

    @classmethod
    def visible_in_chat(cls, chat: Chat):
        return cls.visible_queryset().filter(chat=chat)

    @classmethod
    def visible_for_user(cls, chat: Chat, user: User):
        queryset = cls.visible_in_chat(chat).exclude(hidden_states__user=user)
        if chat.submission:
            submission = chat.submission_record
            if submission.status == SubmissionStatusChoice.DRAFT and submission.role_for(user) != 'author':
                return queryset.none()
            role_value = {
                'author': SubmissionMemberRoleChoice.AUTHOR,
                'reviewer': SubmissionMemberRoleChoice.REVIEWER,
            }.get(submission.role_for(user))
            visible = Q(submission_round__isnull=True) | Q(submission_visible_at__isnull=False)
            if role_value is not None:
                side_user_ids = ChatMember.objects.filter(
                    chat=chat,
                    status=ChatMemberStatusChoice.ACTIVE,
                    submission_role=role_value,
                ).values_list('user_id', flat=True)
                visible |= Q(submission_round=submission.current_round, user_id__in=side_user_ids)
            queryset = queryset.filter(visible)
        if not chat.group:
            return queryset
        membership = ChatMember.objects.filter(
            chat=chat,
            user=user,
            status=ChatMemberStatusChoice.ACTIVE,
        ).only('joined_at').first()
        if membership is None:
            return queryset.none()
        # Legacy active memberships may predate joined_at; the chat creation time
        # is the earliest safe boundary for those rows.
        return queryset.filter(created_at__gte=membership.joined_at or chat.created_at)

    def is_visible_to(self, user: User):
        return self.visible_for_user(self.chat, user).filter(id=self.id).exists()

    @classmethod
    @transaction.atomic
    def create(cls, chat: Chat, user: User, message_type, content, reply_to=None, client_message_id=None, mention_user_ids=None, media_resource=None, *, flash_image=False, is_anonymous=False, anonymous_token='', excerpt=None):
        if message_type in (MessageTypeChoice.SYSTEM, MessageTypeChoice.FORWARD_BUNDLE, MessageTypeChoice.OFFICIAL_NOTICE, MessageTypeChoice.SUBMISSION_INVITE, MessageTypeChoice.VOICE_CALL, MessageTypeChoice.CHRONELLE_INVITE, MessageTypeChoice.WEATHER_CITY_REQUEST):
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        if message_type == MessageTypeChoice.FLASH_IMAGE and (not flash_image or media_resource is not None):
            raise MessageErrors.PAYLOAD_INVALID
        if chat.has_active_member(user):
            chat.require_user_message_allowed(user)
            if is_anonymous and (
                not chat.group or chat.purpose != ChatPurposeChoice.NORMAL or message_type not in {
                    MessageTypeChoice.TEXT, MessageTypeChoice.STICKER, MessageTypeChoice.IMAGE,
                    MessageTypeChoice.LOCATION, MessageTypeChoice.FILE,
                }
            ):
                raise MessageErrors.ANONYMOUS_GROUP_TEXT_ONLY
            if chat.submission:
                chat.submission_record.require_send_allowed(user)
            if reply_to is not None and message_type != MessageTypeChoice.TEXT:
                raise MessageErrors.REPLY_TEXT_ONLY
            if message_type == MessageTypeChoice.TEXT:
                user.require_capability('chat.message.send.text')
                reference = cls.site_reference_from_text(content, user) if reply_to is None and not is_anonymous else None
                if reference is not None:
                    message_type = MessageTypeChoice.STATEMENT if reference['kind'] == 'statement' else MessageTypeChoice.ACTIVITY
                    content = json.dumps(reference, separators=(',', ':'), ensure_ascii=False)
            capability = {
                MessageTypeChoice.IMAGE: 'chat.message.send.image',
                MessageTypeChoice.FLASH_IMAGE: 'chat.message.send.image',
                MessageTypeChoice.AUDIO: 'chat.message.send.audio',
                MessageTypeChoice.LOCATION: 'chat.message.send.location',
                MessageTypeChoice.VIDEO: 'chat.message.send.video',
                MessageTypeChoice.STICKER: 'chat.message.send.sticker',
            }.get(message_type)
            if capability:
                user.require_capability(capability)
            elif message_type == MessageTypeChoice.FILE:
                user.require_capability('chat.message.send.file')
            if message_type == MessageTypeChoice.FLASH_IMAGE:
                user.require_capability('chat.message.flash_image')
            if reply_to is not None and (
                reply_to.chat_id != chat.id
                or reply_to.is_deleted
                or not reply_to.is_visible_to(user)
            ):
                raise MessageErrors.REPLY_TARGET_INVALID
            normalized_client_id = (client_message_id or '').strip()[:cls.vldt.MAX_CLIENT_MESSAGE_ID_LENGTH] or None
            if normalized_client_id:
                existing = cls.objects.filter(
                    chat=chat,
                    user=user,
                    client_message_id=normalized_client_id,
                ).first()
                if existing is not None:
                    existing._was_created = False
                    return existing
            reply_excerpt = None
            if excerpt is not None:
                if reply_to is None:
                    raise MessageErrors.REPLY_TARGET_INVALID
                reply_excerpt = reply_to.verify_excerpt(excerpt)
            if media_resource is not None:
                expected_kind = cls.MEDIA_KIND_BY_TYPE.get(message_type)
                if (
                    expected_kind is None
                    or not media_resource.can_be_used_by(user)
                    or media_resource.kind != MediaAsset.kind_for_name(expected_kind)
                    or media_resource.asset.status == MediaAsset.STATUS_FAILED
                    or not media_resource.library_active
                ):
                    raise MessageErrors.MEDIA_ASSET_INVALID
                normalized_content = ''
            elif message_type == MessageTypeChoice.FLASH_IMAGE:
                normalized_content = ''
            else:
                normalized_content = cls.normalize_content(message_type, content)
            if message_type == MessageTypeChoice.ACTIVITY:
                reference = cls._parse_payload(normalized_content)
                if reference.get('kind') == 'number_duel_room':
                    from Activity.models import NumberDuel
                    from Activity.table_activity import activity_run
                    run = activity_run(reference.get('activity_key'), user, ('number_duel',))
                    if not run or not NumberDuel.objects.filter(code=reference.get('room_code'),
                            run__campaign_id=run.campaign_id).filter(
                                Q(run=run) | Q(host=user) | Q(guest=user)).exists():
                        raise MessageErrors.PAYLOAD_INVALID
                elif reference.get('kind') in ('landlord_room', 'table_room'):
                    from Activity.models import FourPlayerTable, LandlordTable
                    from Activity.table_activity import BETWEEN_ROUNDS, FOUR_PLAYER_MODES, ROOM_WAIT, activity_run, eligible
                    model = LandlordTable if reference['kind'] == 'landlord_room' else FourPlayerTable
                    run = activity_run(reference.get('activity_key'), user,
                                       ('landlord',) if model is LandlordTable else FOUR_PLAYER_MODES)
                    if (not run or not eligible(user) or not model.objects.filter(
                            code=reference.get('room_code'), run__campaign_id=run.campaign_id, seats__user=user,
                            status__in=BETWEEN_ROUNDS,
                            updated_at__gt=timezone.now() - datetime.timedelta(seconds=ROOM_WAIT)).exists()):
                        raise MessageErrors.PAYLOAD_INVALID
            if message_type in (15, 16, 17, 18):
                from Message.shared_references import payload
                payload(message_type, cls._parse_payload(normalized_content), user, require_access=True)
            if message_type == MessageTypeChoice.STICKER:
                from Sticker.models import StickerAsset, UserSticker
                sticker_payload = cls._parse_payload(content)
                asset = None
                if sticker_payload.get('sticker_id'):
                    sticker = UserSticker.objects.filter(
                        id=sticker_payload.get('sticker_id'),
                        user=user,
                    ).select_related('asset').first()
                    asset = sticker.asset if sticker is not None else None
                elif sticker_payload.get('asset_id'):
                    asset = StickerAsset.objects.filter(id=sticker_payload.get('asset_id')).first()
                if asset is None:
                    raise MessageErrors.PAYLOAD_INVALID
                normalized_content = json.dumps(
                    dict(kind='sticker', asset_id=asset.id),
                    separators=(',', ':'),
                )
            map_access_viewer = None
            if message_type == MessageTypeChoice.MAP_ACCESS:
                payload = cls._parse_payload(normalized_content)
                if not payload.get('chat_grant'):
                    if not chat.direct:
                        raise MessageErrors.MAP_ACCESS_DIRECT_ONLY
                    active_members = list(
                        ChatMember.objects.filter(
                            chat=chat,
                            status=ChatMemberStatusChoice.ACTIVE,
                        ).select_related('user')
                    )
                    peers = [member.user for member in active_members if member.user_id != user.id and not member.user.is_deleted]
                    if len(peers) != 1:
                        raise MessageErrors.MAP_ACCESS_DIRECT_ONLY
                    map_access_viewer = peers[0]
                    target_user_id = payload.get('target_user_id')
                    if target_user_id is not None and int(target_user_id) != map_access_viewer.id:
                        raise MessageErrors.MAP_ACCESS_TARGET_INVALID
            from Activity.record_shop import decorate_message, equipped_message_bubble
            preference = None if is_anonymous else equipped_message_bubble(chat, user, lock_felt=True)
            try:
                with transaction.atomic():
                    appearance = {}
                    if is_anonymous:
                        from User.anonymous_persona import resolve_persona
                        appearance['anonymous_persona'] = resolve_persona(user, 'chat', chat.id, anonymous_token)
                    message = cls.objects.create(
                        chat=chat,
                        user=user,
                        type=message_type,
                        is_anonymous=bool(is_anonymous),
                        appearance=appearance,
                        content=normalized_content,
                        media_resource=media_resource,
                        reply_to=reply_to,
                        reply_excerpt=reply_excerpt,
                        client_message_id=normalized_client_id,
                        submission_round=chat.submission_record.current_round if chat.submission else None,
                    )
            except IntegrityError:
                if normalized_client_id is None:
                    raise
                message = cls.objects.get(chat=chat, user=user, client_message_id=normalized_client_id)
                message._was_created = False
                return message
            message._was_created = True
            if message.type == MessageTypeChoice.MAP_ACCESS and map_access_viewer is not None:
                from TravelMap.models import MapAccessGrant
                MapAccessGrant.grant(user, map_access_viewer)
            if not chat.submission:
                from Activity.models import ActivityService
                ActivityService.record_starry_night_chat(user, message.id, occurred_at=message.created_at)
            if message.type in cls.MEDIA_KIND_BY_TYPE and message.media_resource_id is None:
                payload = cls._parse_payload(message.content)
                asset = MediaAsset.queue(
                    message.source_media_key(), message.source_media_uri(),
                    MediaAsset.kind_for_name(cls.MEDIA_KIND_BY_TYPE[message.type]),
                    mime_type=payload.get('mime_type'),
                    duration_seconds=payload.get('duration_seconds'),
                    file_size=payload.get('file_size'),
                )
                message.media_resource = MediaResource.acquire(
                    owner=user,
                    asset=asset,
                    kind=MediaAsset.kind_for_name(cls.MEDIA_KIND_BY_TYPE[message.type]),
                    file_name=payload.get('file_name'),
                )
                message.content = ''
                message.save(update_fields=['media_resource', 'content'])
            if message.media_resource_id:
                message.media_resource.recalculate_reference_count()
            if message.type == MessageTypeChoice.TEXT:
                link_preview = LinkPreview.queue_for_text(message.content, requester=user, initial=True)
                UserEmojiUsage.record_text(user, message.content)
                if link_preview is not None:
                    user.award_growth('explore:link')
                    if not chat.submission and not message.is_anonymous:
                        from Activity.record_shop import register_share
                        register_share(message, 'chat', link_preview)
            elif message.type == MessageTypeChoice.STICKER:
                from Sticker.models import UserStickerUsage
                UserStickerUsage.record_asset(user, asset)
            exploration_event = {
                MessageTypeChoice.IMAGE: 'explore:image',
                MessageTypeChoice.AUDIO: 'explore:audio',
                MessageTypeChoice.VIDEO: 'explore:video',
                MessageTypeChoice.LOCATION: 'explore:location',
                MessageTypeChoice.FILE: 'explore:file',
                MessageTypeChoice.STICKER: 'explore:sticker_send',
                MessageTypeChoice.MAP_ACCESS: 'explore:map_access',
                MessageTypeChoice.STATEMENT: 'explore:share_statement',
            }.get(message.type)
            if exploration_event:
                user.award_growth(exploration_event)
            if reply_to is not None:
                user.award_growth('explore:message_reply')
            if message.type != MessageTypeChoice.SYSTEM:
                message._award_interaction_growth()
            if message.type == MessageTypeChoice.TEXT:
                from Chat.models import ChatMessageMention
                token_user_ids = cls.mention_user_ids_from_content(message.content)
                ChatMessageMention.record(message, token_user_ids or mention_user_ids)
            decorate_message(message, preference)
            MessageEvent.record_created(message)
            return message
        raise MessageErrors.NOT_A_MEMBER

    @classmethod
    def create_system(cls, chat: Chat, user: User, event: str, *, media_resource=None, client_message_id=None, **details):
        if not chat.has_active_member(user):
            raise MessageErrors.NOT_A_MEMBER
        payload = {
            'kind': 'system',
            'event': str(event).strip(),
            'actor_name': user.name,
            **{key: value for key, value in details.items() if value is not None},
            'actor_user_id': user.id,
        }
        content = json.dumps(payload, separators=(',', ':'), ensure_ascii=False)
        if len(content) > cls.vldt.MAX_CONTENT_LENGTH:
            raise MessageErrors.CONTENT_TOO_LONG
        fields = dict(type=MessageTypeChoice.SYSTEM, content=content, media_resource=media_resource)
        if client_message_id:
            message, created = cls.objects.get_or_create(
                chat=chat, user=user, client_message_id=client_message_id, defaults=fields,
            )
        else:
            message = cls.objects.create(chat=chat, user=user, **fields)
            created = True
        if created:
            MessageEvent.record_created(message)
        message._was_created = created
        return message

    @classmethod
    def create_invitation_response(cls, target, actor, kind, outcome, *, client_message_id=None):
        response = cls.create_system(
            target.chat, actor, 'invitation_response',
            client_message_id=client_message_id or f'invitation-response-{target.pk}',
            target_message_id=target.pk, invitation_kind=kind, invitation_outcome=outcome,
        )
        if response._was_created:
            Chat.objects.filter(pk=target.chat_id, last_chat_at__lt=response.created_at).update(last_chat_at=response.created_at)
        return response

    @classmethod
    def create_official_notice(cls, recipient: User, actor: User, event: str, **details):
        if recipient.space_id != actor.space_id:
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        if not (actor.is_official or actor.is_space_operator):
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        official = recipient.space.ensure_official_user()
        chat = Chat.get_or_create_direct(official, recipient)
        payload = {
            'kind': 'official_notice',
            'event': str(event).strip(),
            **{key: value for key, value in details.items() if value is not None},
            'actor_user_id': actor.id,
            'actor_name': actor.name,
        }
        content = json.dumps(payload, separators=(',', ':'), ensure_ascii=False)
        if len(content) > cls.vldt.MAX_CONTENT_LENGTH:
            raise MessageErrors.CONTENT_TOO_LONG
        message = cls.objects.create(
            chat=chat,
            user=official,
            type=MessageTypeChoice.OFFICIAL_NOTICE,
            content=content,
        )
        MessageEvent.record_created(message)
        from User.models import NotificationEvent
        NotificationEvent.emit_message_notifications(message, actor=official)
        return message

    @classmethod
    def create_submission_invite(cls, invitation):
        chat = Chat.get_or_create_direct(invitation.inviter, invitation.invitee)
        message = cls.objects.create(
            chat=chat,
            user=invitation.inviter,
            type=MessageTypeChoice.SUBMISSION_INVITE,
            content=cls.submission_invite_content(invitation),
        )
        MessageEvent.record_created(message)
        from User.models import NotificationEvent
        NotificationEvent.emit_message_notifications(message, actor=invitation.inviter)
        return message

    @staticmethod
    def submission_invite_content(invitation):
        return json.dumps(
            {'kind': 'submission_invite', 'invitation_id': invitation.id, 'research': invitation.chat.purpose == ChatPurposeChoice.RESEARCH},
            separators=(',', ':'),
        )

    @classmethod
    def record_submission_invite_response(cls, invitation, actor, outcome):
        target = cls.objects.filter(
            type=MessageTypeChoice.SUBMISSION_INVITE, user_id=invitation.inviter_id,
            content=cls.submission_invite_content(invitation), is_deleted=False, chat__is_deleted=False,
            chat__space_id=invitation.chat.space_id,
        ).select_related('chat').first()
        if target is None or not target.chat.direct or not target.chat.has_active_member(actor):
            return
        MessageEvent.objects.create(message=target, chat=target.chat, actor=actor, type=MessageEventTypeChoice.UPDATED)
        kind = 'research' if invitation.chat.purpose == ChatPurposeChoice.RESEARCH else 'submission'
        cls.create_invitation_response(target, actor, kind, outcome)

    @classmethod
    def forward_individual(cls, source, chat: Chat, user: User, *, excerpt_text=None):
        chat.require_user_message_allowed(user)
        if source.type == MessageTypeChoice.AUDIO and source.user_id != user.pk:
            raise MessageErrors.FORWARD_AUDIO_BUNDLE_ONLY
        if source.type in (MessageTypeChoice.SYSTEM, MessageTypeChoice.OFFICIAL_NOTICE, MessageTypeChoice.SUBMISSION_INVITE, MessageTypeChoice.MAP_ACCESS, MessageTypeChoice.FORWARD_BUNDLE, MessageTypeChoice.VOICE_CALL, MessageTypeChoice.CHRONELLE_INVITE, MessageTypeChoice.WEATHER_CITY_REQUEST):
            raise MessageErrors.FORWARD_UNSUPPORTED
        if not chat.has_active_member(user):
            raise MessageErrors.NOT_A_MEMBER
        if source.type == MessageTypeChoice.FLASH_IMAGE and source.user_id != user.pk:
            raise MessageErrors.FORWARD_UNSUPPORTED
        if source.type == MessageTypeChoice.FLASH_IMAGE:
            user.require_capability('chat.message.flash_image')
        if source.type in (15, 16, 17, 18):
            from Message.shared_references import payload
            payload(source.type, cls._parse_payload(source.content), user, require_access=True)
        from Activity.record_shop import decorate_message, equipped_message_bubble
        with transaction.atomic():
            preference = equipped_message_bubble(chat, user, lock_felt=True)
            if preference is None and not source.is_anonymous and source.appearance.get('record_shop'):
                User.objects.select_for_update().only('id').get(pk=user.pk)
            message = cls.objects.create(
                chat=chat,
                user=user,
                type=source.type,
                content=source.content if excerpt_text is None else excerpt_text,
                media_resource=source.media_resource.clone_for(user) if source.media_resource_id else None,
            )
            decorate_message(message, preference, forwarded_source=source)
            if message.type == MessageTypeChoice.TEXT:
                LinkPreview.queue_for_text(message.content, requester=user, initial=True)
        message._was_created = True
        message._award_interaction_growth()
        MessageEvent.record_created(message)
        if message.media_resource_id:
            message.media_resource.recalculate_reference_count()
        if source.type == MessageTypeChoice.FLASH_IMAGE:
            from Message.flash_images import copy_delivery
            copy_delivery(source, message, user)
        return message

    @classmethod
    def forward_bundle_message(cls, bundle, chat: Chat, user: User):
        chat.require_user_message_allowed(user)
        if not chat.has_active_member(user):
            raise MessageErrors.NOT_A_MEMBER
        flash_items = list(bundle.items.filter(message_type=MessageTypeChoice.FLASH_IMAGE).select_related('original_message'))
        if flash_items:
            user.require_capability('chat.message.flash_image')
        from Activity.record_shop import decorate_message, equipped_message_bubble
        with transaction.atomic():
            preference = equipped_message_bubble(chat, user, felt_only=True, lock_felt=True)
            message = cls.objects.create(
                chat=chat,
                user=user,
                type=MessageTypeChoice.FORWARD_BUNDLE,
                content=json.dumps(dict(kind='forward_bundle'), separators=(',', ':')),
                forward_bundle=bundle,
            )
            decorate_message(message, preference)
        message._was_created = True
        message._award_interaction_growth()
        MessageEvent.record_created(message)
        for resource_id in bundle.items.exclude(media_resource__isnull=True).values_list('media_resource_id', flat=True).distinct():
            MediaResource.objects.get(id=resource_id).recalculate_reference_count()
        from Message.flash_images import copy_delivery
        for item in flash_items:
            copy_delivery(item.original_message, message, user, position=item.position)
        return message

    @classmethod
    def chat_activity(cls, queryset):
        return queryset.filter(
            ~Q(type=MessageTypeChoice.SYSTEM)
            | Q(type=MessageTypeChoice.SYSTEM, content__startswith='{"kind":"system","event":"weather_city_request",')
            | Q(type=MessageTypeChoice.SYSTEM, content__startswith='{"kind":"system","event":"invitation_response",')
            | Q(type=MessageTypeChoice.SYSTEM, content__startswith='{"kind":"system","event":"anniversary_added",')
        )

    @classmethod
    def latest_preview_for_user(cls, chat: Chat, user: User = None):
        queryset = cls.visible_for_user(chat, user) if user is not None else cls.visible_in_chat(chat)
        return cls.chat_activity(queryset).select_related(
            'media_resource__asset__audio_transcript',
        ).order_by('-created_at').first()

    def system_message_text(self, viewer: User = None, *, tokenize=False):
        payload = self._parse_payload(self.content)
        if payload.get('kind') not in {'system', 'official_notice'}:
            return _('System message')

        actor = str(payload.get('actor_name') or self.user.name or '').strip()
        def identity(user_id,name):
            if tokenize and isinstance(user_id,int) and user_id>0:return f'<@{user_id}>'
            if user_id is not None and user_id==getattr(viewer,'id',None):
                with override(getattr(viewer,'language',None)):return _('Me')
            return name
        actor_id=payload.get('actor_user_id') if payload.get('kind')=='official_notice' else self.user_id
        actor=identity(actor_id,actor)
        member_ids=payload.get('member_user_ids') or []
        member_names=[identity(member_ids[index] if index<len(member_ids) else None,str(name).strip()) for index,name in enumerate(payload.get('member_names') or []) if str(name).strip()]
        language = getattr(viewer, 'language', None)
        with override(language):
            names = _('、').join(member_names)
            event = payload.get('event')
            if event == 'weather_city_request':
                recipient = payload.get('weather_city_recipient_id')
                if getattr(viewer, 'pk', None) == recipient:
                    return _('%(actor)s asked you to share your city') % dict(actor=actor)
                return _('%(actor)s asked for the city to use for chat weather') % dict(actor=actor)
            if event == 'anniversary_added':
                return _('%(actor)s added an anniversary “%(title)s” · %(day)s') % dict(
                    actor=actor, title=payload.get('anniversary_title', ''), day=payload.get('anniversary_day', ''))
            if event == 'invitation_response':
                outcome = payload.get('invitation_outcome')
                kind = payload.get('invitation_kind')
                if kind == 'city':
                    text = _('%(actor)s shared their city') if outcome == 'shared' else _('%(actor)s declined to share their city')
                    return text % {'actor': actor}
                if outcome == 'joined':
                    return _('%(actor)s joined the open invitation') % {'actor': actor}
                invitation = {
                    'calendar': _('calendar invitation'),
                    'research': _('research invitation'),
                    'submission': _('submission invitation'),
                }.get(kind, _('invitation'))
                text = _('%(actor)s accepted the %(invitation)s') if outcome == 'accepted' else _('%(actor)s declined the %(invitation)s')
                return text % {'actor': actor, 'invitation': invitation}
            if event == 'bgm_entrance':
                return _('%(actor)s entered the chat with “%(song)s”') % dict(actor=actor, song=str(payload.get('song_title') or ''))
            if event == 'blocked_word_request':
                return _('%(actor)s requested a chat blocked word') % dict(actor=actor)
            if event == 'blocked_word_added':
                return _('%(actor)s added the chat blocked word “%(word)s”') % dict(
                    actor=actor, word=str(payload.get('word') or '').strip(),
                )
            if event == 'blocked_word_removed':
                return _('%(actor)s removed the chat blocked word “%(word)s”') % dict(
                    actor=actor, word=str(payload.get('word') or '').strip(),
                )
            if event == 'group_created':
                if member_names:
                    return _('%(actor)s created the group and invited %(names)s') % dict(actor=actor, names=names)
                return _('%(actor)s created the group') % dict(actor=actor)
            if event == 'members_invited':
                return _('%(actor)s invited %(names)s to the group') % dict(actor=actor, names=names)
            if event == 'members_removed':
                return _('%(actor)s removed %(names)s from the group') % dict(actor=actor, names=names)
            if event == 'member_left':
                return _('%(actor)s left the group') % dict(actor=actor)
            if event == 'group_renamed':
                return _('%(actor)s renamed the group to “%(title)s”') % dict(
                    actor=actor,
                    title=str(payload.get('new_title') or '').strip(),
                )
            if event == 'ownership_transferred':
                return _('%(actor)s transferred group ownership to %(owner)s') % dict(
                    actor=actor,
                    owner=identity(payload.get('new_owner_user_id'),str(payload.get('new_owner_name') or '').strip()),
                )
            if event == 'group_member_muted':
                duration = {
                    '10s': _('10 seconds'),
                    '2m': _('2 minutes'),
                    '10m': _('10 minutes'),
                    '1h': _('1 hour'),
                    '6h': _('6 hours'),
                    '1d': _('1 day'),
                    '7d': _('7 days'),
                    'permanent': _('permanently'),
                }.get(payload.get('duration'), _('temporarily'))
                return _('%(actor)s muted %(member)s for %(duration)s') % dict(
                    actor=actor,
                    member=identity(payload.get('member_user_id'),str(payload.get('member_name') or '').strip()),
                    duration=duration,
                )
            if event == 'group_member_unmuted':
                return _('%(actor)s lifted the group mute for %(member)s') % dict(
                    actor=actor,
                    member=identity(payload.get('member_user_id'),str(payload.get('member_name') or '').strip()),
                )
            if event == 'message_pinned':
                return _('%(actor)s locked a message') % dict(actor=actor)
            if event == 'message_unpinned':
                return _('%(actor)s unlocked a message') % dict(actor=actor)
            if event == 'message_recalled':
                return _('%(actor)s recalled a message') % dict(actor=actor)
            if event == 'operator_assigned':
                return _('You are now a space operator. You can manage Square mutes and publish merged chat records as posts.')
            if event == 'operator_removed':
                return _('Your space operator role has been removed. Operator permissions are no longer available.')
            if event == 'space_group_member_joined':
                return _('Welcome %(member)s to %(space)s') % dict(
                    member=identity(payload.get('member_user_id'),str(payload.get('member_name') or '').strip()),
                    space=str(payload.get('space_name') or '').strip(),
                )
            if event == 'space_group_created':
                return _('%(actor)s successfully created “%(title)s”') % dict(
                    actor=actor,
                    title=str(payload.get('group_title') or '').strip(),
                )
            if event == 'travel_map_shared':
                target=_('this chat')
                if self.chat_id:
                    if self.chat.direct:
                        from Chat.models import ChatMember
                        peer=ChatMember.objects.filter(chat_id=self.chat_id).exclude(user_id=self.user_id).select_related('user').first()
                        if peer:target=identity(peer.user_id,peer.user.name)
                    else:target=self.chat.title or target
                return _('%(actor)s shared footprints with %(target)s') % dict(actor=actor,target=target)
            if event == 'square_muted':
                duration = {
                    '1d': _('1 day'),
                    '3d': _('3 days'),
                    '7d': _('7 days'),
                    '30d': _('30 days'),
                    'permanent': _('permanently'),
                }.get(payload.get('duration'), _('temporarily'))
                return _('Your Square participation has been restricted %(duration)s. Reason: %(reason)s') % dict(
                    duration=duration,
                    reason=str(payload.get('reason') or '').strip(),
                )
            if event == 'square_unmuted':
                return _('Your Square mute has been lifted. You can post and comment again.')
            if event == 'global_chat_muted':
                duration = {
                    '10s': _('10 seconds'),
                    '2m': _('2 minutes'),
                    '10m': _('10 minutes'),
                    '1h': _('1 hour'),
                    '6h': _('6 hours'),
                    '1d': _('1 day'),
                    '7d': _('7 days'),
                    'permanent': _('permanently'),
                }.get(payload.get('duration'), _('temporarily'))
                return _('Your ability to send chat messages has been restricted %(duration)s by the space administrator.') % dict(duration=duration)
            if event == 'global_chat_unmuted':
                return _('Your global chat mute has been lifted. You can send messages again.')
            if event == 'submission_revision':
                return _('Submission “%(title)s” needs changes') % dict(
                    title=str(payload.get('submission_title') or '').strip(),
                )
            if event == 'submission_submitted':
                return _('Submission “%(title)s” is ready for review') % dict(
                    title=str(payload.get('submission_title') or '').strip(),
                )
            if event == 'submission_terminate':
                return _('Submission “%(title)s” was closed as noncompliant') % dict(
                    title=str(payload.get('submission_title') or '').strip(),
                )
            if event == 'submission_ready':
                return _('Submission “%(title)s” passed review and is awaiting publication') % dict(
                    title=str(payload.get('submission_title') or '').strip(),
                )
            return str(payload.get('text') or _('System message')).strip()

    def _award_interaction_growth(self):
        if not self.user.verified:
            return
        day = timezone.localdate().isoformat()
        week = timezone.localdate().strftime('%G-W%V')
        user = self.user
        user.award_growth(f'daily:first_verified_communication:{day}')

        media_kind = self.MEDIA_KIND_BY_TYPE.get(self.type)
        if media_kind in {'image', 'audio', 'video'} or self.type == MessageTypeChoice.LOCATION:
            normalized_kind = media_kind or 'location'
            user.award_growth(f'daily:verified_media:{day}:user-{user.id}:{normalized_kind}')

        if self.chat.direct:
            peer = User.objects.filter(
                chat_memberships__chat=self.chat,
                chat_memberships__status=ChatMemberStatusChoice.ACTIVE,
                is_deleted=False,
            ).exclude(id=user.id).first()
            if peer is not None and peer.verified:
                user.award_growth(f'daily:different_contact:{day}:user-{peer.id}')
                prior_peer_message = Message.objects.filter(
                    chat=self.chat,
                    user=peer,
                    created_at__date=timezone.localdate(),
                    is_deleted=False,
                ).exclude(id=self.id).exists()
                if prior_peer_message:
                    user.award_growth(f'daily:verified_conversation:{day}:user-{peer.id}')
                    user.award_growth(f'daily:verified_reply:{day}:user-{peer.id}')
        elif self.chat.group:
            user.award_growth(f'daily:verified_group:{day}:chat-{self.chat_id}')

        week_start = timezone.localdate() - datetime.timedelta(days=timezone.localdate().weekday())
        events = list(
            user.growth_events.filter(category='daily', created_at__date__gte=week_start)
            .values_list('event_key', flat=True)
        )
        week_days = {key.split(':')[2] for key in events if key.startswith('daily:first_verified_communication:')}
        if len(week_days) >= 3:
            user.award_growth(f'weekly:active_3_days:{week}')
        if len(week_days) >= 5:
            user.award_growth(f'weekly:active_5_days:{week}')
        if len({key.rsplit(':', 1)[-1] for key in events if key.startswith('daily:different_contact:')}) >= 3:
            user.award_growth(f'weekly:contacts_3:{week}')
        if len({key.rsplit(':', 1)[-1] for key in events if key.startswith('daily:verified_group:')}) >= 2:
            user.award_growth(f'weekly:groups_2:{week}')
        if len({key.rsplit(':', 1)[-1] for key in events if key.startswith('daily:verified_media:')}) >= 3:
            user.award_growth(f'weekly:media_3:{week}')

    @classmethod
    def _parse_payload(cls, content):
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            raise MessageErrors.PAYLOAD_INVALID
        if not isinstance(payload, dict):
            raise MessageErrors.PAYLOAD_INVALID
        return payload

    @classmethod
    def _normalize_media_content(cls, message_type, content):
        payload = cls._parse_payload(content)
        kind = cls.MEDIA_KIND_BY_TYPE.get(message_type)
        if not kind:
            raise MessageErrors.TYPE_INVALID

        key = validate_message_media_key(kind, payload.get('key'))
        normalized = dict(
            kind=kind,
            uri=avatar_uri_for_key(key),
        )
        mime_type = (str(payload.get('mime_type') or '').strip())[:100]
        if mime_type:
            normalized['mime_type'] = mime_type
        if message_type == MessageTypeChoice.AUDIO:
            try:
                duration_seconds = float(payload.get('duration_seconds'))
            except (TypeError, ValueError):
                raise MessageErrors.AUDIO_DURATION_INVALID
            if duration_seconds <= 0 or duration_seconds > cls.vldt.MAX_AUDIO_DURATION_SECONDS:
                raise MessageErrors.AUDIO_DURATION_INVALID
            normalized['duration_seconds'] = round(duration_seconds, 1)
        if message_type == MessageTypeChoice.FILE:
            file_name = os.path.basename(str(payload.get('file_name') or '').strip())[:180]
            if not file_name:
                raise MessageErrors.PAYLOAD_INVALID
            try:
                file_size = max(0, int(payload.get('file_size') or 0))
            except (TypeError, ValueError):
                raise MessageErrors.PAYLOAD_INVALID
            normalized['file_name'] = file_name
            normalized['file_size'] = file_size
        return json.dumps(normalized, separators=(',', ':'), ensure_ascii=False)

    @classmethod
    def statement_reference_from_text(cls, content, user):
        from Square.models import Statement
        from Message.site_links import space_site_link

        for match in LinkPreview.URL_RE.finditer(content or ''):
            raw_url = match.group(0).rstrip(LinkPreview.TRAILING_PUNCTUATION)
            link = space_site_link(raw_url, user.space.slug)
            if link is None:
                continue
            path_match = re.fullmatch(r'/app/square/statements/(\d+)/?', link[1])
            if path_match is None:
                continue
            statement_id = path_match[1]
            statement = Statement.visible_for(user).filter(id=int(statement_id)).first()
            if statement is None:
                continue
            return dict(kind='statement', statement_id=statement.id, url=raw_url, text=(content or '').strip())
        return None

    @classmethod
    def site_reference_from_text(cls, content, user):
        from Activity.models import ActivityCampaign, NumberDuel
        from Message.site_links import space_site_link

        for match in LinkPreview.URL_RE.finditer(content or ''):
            raw_url = match.group(0).rstrip(LinkPreview.TRAILING_PUNCTUATION)
            link = space_site_link(raw_url, user.space.slug)
            if link is None:
                continue
            parsed, path = link
            if re.fullmatch(r'/app/square/statements/\d+/?', path):
                reference = cls.statement_reference_from_text(raw_url, user)
                if reference:
                    return {**reference, 'text': (content or '').strip()}
                continue
            room_path = re.fullmatch(r'/app/number-duel/([A-Z2-9]{8})/?', path)
            activity_path = re.fullmatch(r'/app/square/activities/([a-zA-Z0-9_-]+)/?', path)
            campaign = None
            room_code = room_path[1] if room_path else None
            if activity_path:
                campaign = ActivityCampaign.objects.filter(key=activity_path[1], enabled=True).first()
                legacy_rooms = parse_qs(parsed.query).get('room', [])
                if legacy_rooms:
                    if len(legacy_rooms) != 1 or not re.fullmatch(r'[A-Z2-9]{8}', legacy_rooms[0]):
                        continue
                    room_code = legacy_rooms[0]
            if room_code:
                rooms = NumberDuel.objects.select_related('run__campaign').filter(
                    code=room_code, run__space=user.space, run__campaign__enabled=True)
                if activity_path:
                    if campaign is None:
                        continue
                    rooms = rooms.filter(run__campaign=campaign)
                room = rooms.first()
                if room is None or room.run.campaign.config.get('mode') != 'number_duel':
                    continue
                campaign = room.run.campaign
            if campaign:
                return dict(kind='number_duel_room' if room_code else 'activity',
                            **({'room_code': room_code} if room_code else {}),
                            activity_key=campaign.key, title=campaign.title, url=raw_url)
        return None

    @classmethod
    def normalize_content(cls, message_type, content):
        if message_type in (15, 16, 17, 18):
            from Message.shared_references import normalize
            return json.dumps(normalize(message_type, content), separators=(',', ':'), ensure_ascii=False)
        if message_type in (MessageTypeChoice.TEXT, MessageTypeChoice.SYSTEM):
            normalized = (content or '').strip()
            if not normalized:
                raise MessageErrors.CONTENT_EMPTY
            if len(normalized) > cls.vldt.MAX_CONTENT_LENGTH:
                raise MessageErrors.CONTENT_TOO_LONG
            return normalized

        if message_type in cls.MEDIA_KIND_BY_TYPE:
            normalized = cls._normalize_media_content(message_type, content)
            if len(normalized) > cls.vldt.MAX_CONTENT_LENGTH:
                raise MessageErrors.CONTENT_TOO_LONG
            return normalized

        if message_type == MessageTypeChoice.LOCATION:
            payload = cls._parse_payload(content)
            try:
                latitude = round(float(payload.get('latitude')), 6)
                longitude = round(float(payload.get('longitude')), 6)
            except (TypeError, ValueError):
                raise MessageErrors.PAYLOAD_INVALID
            if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
                raise MessageErrors.PAYLOAD_INVALID
            address = str(payload.get('address') or '').strip()[:500]
            geocoding_provider = str(payload.get('geocoding_provider') or '').strip()[:32]
            if not address:
                try:
                    from Message.image_metadata import reverse_geocode
                    address, geocoding_provider = reverse_geocode(latitude, longitude)
                except Exception:
                    pass
            normalized_payload = dict(
                kind='location',
                latitude=latitude,
                longitude=longitude,
                address=address,
                geocoding_provider=geocoding_provider,
            )
            normalized = json.dumps(
                normalized_payload,
                separators=(',', ':'),
                ensure_ascii=False,
            )
            if len(normalized) > cls.vldt.MAX_CONTENT_LENGTH:
                raise MessageErrors.CONTENT_TOO_LONG
            return normalized

        if message_type == MessageTypeChoice.MAP_ACCESS:
            payload = cls._parse_payload(content)
            if payload.get('chat_grant') is True:
                normalized = json.dumps(
                    dict(
                        kind='map_access',
                        chat_grant=True,
                        message_key='travel_map_join',
                    ),
                    separators=(',', ':'),
                    ensure_ascii=False,
                )
                if len(normalized) > cls.vldt.MAX_CONTENT_LENGTH:
                    raise MessageErrors.CONTENT_TOO_LONG
                return normalized
            try:
                target_user_id = int(payload.get('target_user_id'))
            except (TypeError, ValueError):
                raise MessageErrors.MAP_ACCESS_TARGET_INVALID
            normalized = json.dumps(
                dict(kind='map_access', target_user_id=target_user_id),
                separators=(',', ':'),
            )
            if len(normalized) > cls.vldt.MAX_CONTENT_LENGTH:
                raise MessageErrors.CONTENT_TOO_LONG
            return normalized

        if message_type == MessageTypeChoice.STATEMENT:
            payload = cls._parse_payload(content)
            try:
                statement_id = int(payload.get('statement_id'))
            except (TypeError, ValueError):
                raise MessageErrors.PAYLOAD_INVALID
            normalized = json.dumps(
                dict(
                    kind='statement',
                    statement_id=statement_id,
                    url=(str(payload.get('url') or '').strip())[:280],
                    text=(str(payload.get('text') or '').strip())[:100],
                ),
                separators=(',', ':'),
                ensure_ascii=False,
            )
            if len(normalized) > cls.vldt.MAX_CONTENT_LENGTH:
                raise MessageErrors.CONTENT_TOO_LONG
            return normalized

        if message_type == MessageTypeChoice.ACTIVITY:
            from Activity.models import ActivityCampaign

            payload = cls._parse_payload(content)
            activity_key = str(payload.get('activity_key') or '').strip()[:80]
            campaign = ActivityCampaign.objects.filter(key=activity_key, enabled=True).first()
            if campaign is None:
                raise MessageErrors.PAYLOAD_INVALID
            room_code = None
            kind = payload.get('kind')
            if kind == 'number_duel_room':
                from Activity.models import NumberDuel
                room_code = str(payload.get('room_code') or '').upper()
                if campaign.config.get('mode') != 'number_duel' or not NumberDuel.objects.filter(code=room_code, run__campaign=campaign).exists():
                    raise MessageErrors.PAYLOAD_INVALID
            elif kind in ('landlord_room', 'table_room'):
                from Activity.table_activity import FOUR_PLAYER_MODES, room_code as normalize_room_code
                modes = ('landlord',) if kind == 'landlord_room' else FOUR_PLAYER_MODES
                room_code = normalize_room_code(payload.get('room_code'))
                if not room_code or campaign.config.get('mode') not in modes:
                    raise MessageErrors.PAYLOAD_INVALID
            normalized = json.dumps(
                dict(
                    kind=kind if room_code else 'activity',
                    **({'room_code': room_code} if room_code else {}),
                    activity_key=campaign.key,
                    url=(str(payload.get('url') or '').strip())[:280],
                    title=(str(payload.get('title') or campaign.title).strip())[:80],
                ),
                separators=(',', ':'),
                ensure_ascii=False,
            )
            if len(normalized) > cls.vldt.MAX_CONTENT_LENGTH:
                raise MessageErrors.CONTENT_TOO_LONG
            return normalized

        if message_type == MessageTypeChoice.STICKER:
            payload = cls._parse_payload(content)
            try:
                asset_id = int(payload.get('asset_id') or payload.get('sticker_id'))
            except (TypeError, ValueError):
                raise MessageErrors.PAYLOAD_INVALID
            normalized = json.dumps(dict(kind='sticker', asset_id=asset_id), separators=(',', ':'))
            if len(normalized) > cls.vldt.MAX_CONTENT_LENGTH:
                raise MessageErrors.CONTENT_TOO_LONG
            return normalized

        raise MessageErrors.TYPE_INVALID

    @classmethod
    def mention_user_ids_from_content(cls, content):
        return list(dict.fromkeys(int(match.group(1)) for match in cls.MENTION_TOKEN_RE.finditer(content or '')))

    def readable_text(self):
        if self.type != MessageTypeChoice.TEXT or '<@' not in self.content:
            return self.content
        mention_names = {
            mention.user_id: mention.user.name
            for mention in self.chat_mentions.all()
        }
        return self.MENTION_TOKEN_RE.sub(
            lambda match: '@' + mention_names.get(int(match.group(1)), _('unknown user')),
            self.content,
        )

    def _blob_path(self, thumbnail: bool = False):
        if not self.media_resource_id:
            return ''
        route_name = 'message blob thumbnail' if thumbnail else 'message blob'
        return reverse(route_name, kwargs={'blob_slug': self.media_resource.asset.blob_slug})

    def media_blob_uri(self, request: HttpRequest = None, thumbnail: bool = False):
        path = self._blob_path(thumbnail=thumbnail)
        if not path:
            return ''
        path = self.media_resource.asset.delivery_path(path, thumbnail=thumbnail)
        if request is None:
            return path
        return request.build_absolute_uri(path)

    @staticmethod
    def _viewer_from_request(request: HttpRequest = None):
        viewer = getattr(request, 'user', None) if request is not None else None
        return viewer if isinstance(viewer, User) else None

    def _payload_for_type(self, request: HttpRequest = None):
        if self.type == MessageTypeChoice.FLASH_IMAGE:
            from Message.flash_images import flash_payload
            return flash_payload(self, self._viewer_from_request(request))
        if self.type in (15, 16, 17, 18):
            from Message.shared_references import payload
            return payload(self.type, self._parse_payload(self.content), self._viewer_from_request(request))
        if self.type == MessageTypeChoice.CHRONELLE_INVITE:
            content = self._parse_payload(self.content)
            return {'kind': 'chronelle_invite', 'calendar_invitation': {
                key: content[key] for key in ('title', 'start', 'end', 'timezone', 'status', 'all_day', 'response_to', 'open_signup')
                if content.get(key) is not None
            }}
        if self.type == MessageTypeChoice.VOICE_CALL:
            return self._parse_payload(self.content)
        if self.type == MessageTypeChoice.TEXT:
            payload = dict(kind='text', text=self.content)
            link_preview = LinkPreview.queue_for_text(self.content)
            if link_preview is not None:
                payload['link_preview'] = link_preview.jsonl()
            return payload
        if self.is_weather_city_request:
            from Chat.weather_city import shared_city_name
            payload = self._parse_payload(self.content)
            viewer = self._viewer_from_request(request)
            name = shared_city_name(self, payload, viewer)
            result = dict(kind='weather_city_request', text=self.weather_city_request_text(viewer), **{
                key: payload[key] for key in ('weather_city_status', 'weather_city_recipient_id') if key in payload
            })
            if name:
                result['weather_city_name'] = name
            return result
        if self.type in (MessageTypeChoice.SYSTEM, MessageTypeChoice.OFFICIAL_NOTICE):
            payload = self._parse_payload(self.content)
            if payload.get('kind') in {'system', 'official_notice'}:
                payload['text'] = self.system_message_text(
                    self._viewer_from_request(request),
                )
                if payload.get('kind')=='system':
                    payload['actor_user_id']=self.user_id
                    payload['reference_text']=self.system_message_text(self._viewer_from_request(request),tokenize=True)
                    references={self.user_id:self.user.name}
                    ids=[*payload.get('member_user_ids',[]),payload.get('member_user_id'),payload.get('new_owner_user_id')]
                    ids=[value for value in ids if isinstance(value,int) and value>0 and value!=self.user_id]
                    if ids:
                        references.update(User.objects.filter(id__in=ids,space_id=self.user.space_id).values_list('id','name'))
                    if payload.get('event')=='travel_map_shared' and self.chat_id and self.chat.direct:
                        from Chat.models import ChatMember
                        references.update(ChatMember.objects.filter(chat_id=self.chat_id).select_related('user').values_list('user_id','user__name'))
                    payload['reference_users']=[dict(user_id=user_id,name=name) for user_id,name in references.items()]
                return payload
            return dict(kind='system', text=self.system_message_text())
        if self.type == MessageTypeChoice.SUBMISSION_INVITE:
            from Chat.models import SubmissionInvite

            reference = self._parse_payload(self.content)
            invitation = SubmissionInvite.objects.filter(id=reference.get('invitation_id')).select_related(
                'chat', 'chat__submission_record', 'inviter', 'invitee',
            ).first()
            if invitation is None:
                return dict(kind='submission_invite', invitation=None)
            return dict(
                kind='submission_invite',
                invitation=invitation.jsonl(self._viewer_from_request(request)),
            )
        if self.type == MessageTypeChoice.LOCATION:
            return self._parse_payload(self.content)
        if self.type == MessageTypeChoice.MAP_ACCESS:
            from TravelMap.models import MapAccessGrant, MapChatGrant
            payload = self._parse_payload(self.content)
            viewer = self._viewer_from_request(request)
            response = dict(
                kind='map_access',
                owner=self.user.tiny_json(),
                target_user_id=payload.get('target_user_id'),
                chat_grant=bool(payload.get('chat_grant')),
                message_key=payload.get('message_key') or '',
            )
            if response['chat_grant']:
                language = getattr(viewer, 'language', None)
                with override(language):
                    response['text'] = _('%(actor)s shared their footprint map with this chat') % dict(
                        actor=self.user.name,
                    )
            if viewer is not None and viewer.space_id == self.user.space_id:
                response['chat_access'] = MapChatGrant.status(self.chat, viewer) if response['chat_grant'] else None
                response['access'] = None if response['chat_grant'] else MapAccessGrant.status_between(viewer, self.user)
            return response
        if self.type == MessageTypeChoice.STATEMENT:
            from Square.models import Statement
            reference = self._parse_payload(self.content)
            viewer = self._viewer_from_request(request)
            response = dict(
                kind='statement',
                statement_id=reference.get('statement_id'),
                url=reference.get('url') or '',
                text=reference.get('text') or '',
                statement=None,
            )
            if viewer is not None and Statement.visible_for(viewer).filter(id=reference.get('statement_id')).exists():
                response['statement'] = Statement.detail(viewer, reference.get('statement_id'), request=request)
            return response
        if self.type == MessageTypeChoice.ACTIVITY:
            from Activity.experience import activity_card
            from Activity.models import ActivityCampaign, SpaceActivity

            reference = self._parse_payload(self.content)
            viewer = self._viewer_from_request(request)
            campaign = ActivityCampaign.objects.filter(
                key=reference.get('activity_key'),
                enabled=True,
            ).first()
            room = None
            activity_run = SpaceActivity.objects.filter(campaign=campaign, space=viewer.space).first() if campaign and viewer else None
            if reference.get('kind') == 'number_duel_room' and activity_run:
                from Activity.models import NumberDuel
                from Activity.number_duel import NumberDuelService
                duel = NumberDuel.objects.select_related('host', 'guest').filter(
                    code=reference.get('room_code'), run__campaign=campaign).first()
                if duel and (duel.run_id == activity_run.pk or viewer.pk in (duel.host_id, duel.guest_id)
                             or (activity_run.is_active() and NumberDuelService.eligible(viewer)
                                 and duel.run.is_active() and duel.status == 'waiting'
                                 and NumberDuelService.eligible(duel.host))):
                    room = NumberDuelService.room_summary(duel, viewer)
            return dict(
                kind='activity',
                **({'room_code': room['code'], 'duel_room': room} if room else {}),
                **({'landlord_room_code': reference['room_code']}
                   if reference.get('kind') == 'landlord_room' and activity_run and reference.get('room_code') else {}),
                **({'table_room_code': reference['room_code']}
                   if reference.get('kind') == 'table_room' and activity_run and reference.get('room_code') else {}),
                activity_key=reference.get('activity_key') or '',
                url=reference.get('url') or '',
                title=reference.get('title') or '',
                activity=activity_card(campaign, activity_run) if activity_run else None,
            )
        if self.type == MessageTypeChoice.STICKER:
            from Sticker.models import StickerAsset
            reference = self._parse_payload(self.content)
            asset = StickerAsset.objects.filter(id=reference.get('asset_id')).first()
            if asset is None:
                return dict(kind='sticker', unavailable=True)
            response = asset.jsonl(request=request)
            response['kind'] = 'sticker'
            return response
        if self.type == MessageTypeChoice.FORWARD_BUNDLE:
            if self.forward_bundle_id is None:
                return dict(kind='forward_bundle', unavailable=True, items=[])
            return self.forward_bundle.jsonl(request=request, delivery=self)
        if self.type == MessageTypeChoice.FILE and not self.media_resource_id and not self.content.lstrip().startswith('{'):
            return dict(kind='file', text=self.content)
        if self.type in self.MEDIA_KIND_BY_TYPE:
            payload = self._parse_payload(self.content) if self.content else {}
            uri = (payload.get('uri') or '').strip()
            response = dict(kind=payload.get('kind') or self.MEDIA_KIND_BY_TYPE[self.type])
            if self.media_resource_id:
                response['uri'] = self.media_blob_uri(request=request)
                if self.type in (MessageTypeChoice.IMAGE, MessageTypeChoice.VIDEO):
                    response['thumbnail_uri'] = self.media_blob_uri(request=request, thumbnail=True)
            elif uri:
                response['uri'] = uri if payload.get('bgm_entrance') is True else sign_private_download_url(uri)
                if self.type == MessageTypeChoice.IMAGE:
                    response['thumbnail_uri'] = build_message_image_thumbnail_uri(uri)
                elif self.type == MessageTypeChoice.VIDEO:
                    response['thumbnail_uri'] = build_message_video_thumbnail_uri(uri)
            resource = self.media_resource
            metadata = resource.asset if resource is not None else None
            mime_type = (metadata.mime_type if metadata is not None else str(payload.get('mime_type') or '').strip())[:100]
            if mime_type:
                response['mime_type'] = mime_type
            if self.type == MessageTypeChoice.AUDIO:
                response['duration_seconds'] = metadata.duration_seconds if metadata is not None else payload.get('duration_seconds')
                if payload.get('bgm_entrance') is True:
                    response.update({key: payload.get(key) for key in ('bgm_entrance', 'song_title', 'song_author', 'system_message_id')})
            if self.type == MessageTypeChoice.FILE:
                response['file_name'] = (resource.file_name if resource is not None else payload.get('file_name')) or '文件'
                response['file_size'] = (metadata.file_size if metadata is not None else payload.get('file_size')) or 0
            if self.type == MessageTypeChoice.IMAGE:
                metadata = self.media_resource.asset if self.media_resource_id else None
                if metadata is not None:
                    response['image_metadata'] = metadata.jsonl()
            elif self.type == MessageTypeChoice.VIDEO:
                metadata = self.media_resource.asset if self.media_resource_id else None
                if metadata is not None:
                    response['video_metadata'] = metadata.jsonl()
            return response
        return None

    def preview_text(self):
        if self.is_weather_city_request:
            return self.weather_city_request_text()
        if self.type == MessageTypeChoice.VOICE_CALL:
            return str(_('Call'))
        if self.type == MessageTypeChoice.TEXT:
            return self.readable_text()
        if self.type == MessageTypeChoice.OFFICIAL_NOTICE or (
            self.type == MessageTypeChoice.SYSTEM and self._parse_payload(self.content).get('event') in ('invitation_response', 'anniversary_added')
        ):
            return self.system_message_text()
        if self.type == MessageTypeChoice.SUBMISSION_INVITE and self._parse_payload(self.content).get('research'):
            return '[课题邀请]'
        if self.type == MessageTypeChoice.CHRONELLE_INVITE and self._parse_payload(self.content).get('response_to'):
            return '[邀约回应]'
        return self.PREVIEW_TEXT_BY_TYPE.get(self.type, self.content)

    def _dictify_user(self):
        if self.is_anonymous:
            speaker = dict(user_id=0, name=str(_('Anonymous user')), anonymous=True, official=False,
                           avatar_type='preset', avatar_uri='')
            persona = (self.appearance or {}).get('anonymous_persona')
            if persona:
                speaker['anonymous_persona'] = persona
            return speaker
        payload = self.user.tiny_json()
        payload.update(self.appearance or {})
        return payload

    def _dictify_created_at(self):
        return self.created_at.timestamp()

    def _dictify_content(self):
        return self.preview_text()

    def excerpt_body(self):
        """Match LinkedMessageText: resolve mentions and omit the separate preview URL."""
        text = self.readable_text()
        first = LinkPreview.URL_RE.search(text)
        if not first:
            return text
        def clean(match):
            return match.group().rstrip(LinkPreview.TRAILING_PUNCTUATION)
        hidden = clean(first)
        return LinkPreview.URL_RE.sub(lambda match: '' if clean(match) == hidden else clean(match), text)

    def verify_excerpt(self, excerpt):
        if self.type != MessageTypeChoice.TEXT or self.is_deleted:
            raise MessageErrors.PAYLOAD_INVALID
        offset, text = excerpt.get('offset'), excerpt.get('text')
        if type(offset) is not int or offset < 0 or not isinstance(text, str) or not text.strip():
            raise MessageErrors.PAYLOAD_INVALID
        body = self.excerpt_body()
        if body[offset:offset + len(text)] != text:
            raise MessageErrors.PAYLOAD_INVALID
        return dict(offset=offset, text=text)

    def _reply_to_payload(self, request: HttpRequest = None):
        if self.reply_to_id is None:
            return None
        reply_to = self.reply_to
        viewer = self._viewer_from_request(request)
        if viewer is not None and not Message.visible_for_user(self.chat, viewer).filter(id=reply_to.id).exists():
            return dict(
                message_id=reply_to.id,
                user=None,
                type=reply_to.type,
                content='消息不可见',
                is_deleted=True,
            )
        result = dict(
            message_id=reply_to.id,
            user=reply_to._dictify_user() if reply_to.is_anonymous else reply_to.user.tiny_json(),
            type=reply_to.type,
            content='消息已删除' if reply_to.is_deleted else reply_to.preview_text(),
            is_deleted=reply_to.is_deleted,
        )
        if self.reply_excerpt and not reply_to.is_deleted:
            body = reply_to.excerpt_body()
            start, text = self.reply_excerpt['offset'], self.reply_excerpt['text']
            result['content'] = text
            if body[start:start + len(text)] == text:
                result['excerpt'] = dict(offset=start, before=body[:start][-24:], after=body[start + len(text):][:24])
        return result

    def source_media_uri(self):
        if self.type not in self.MEDIA_KIND_BY_TYPE:
            return ''
        if self.media_resource_id:
            return self.media_resource.asset.source_uri
        if self.type == MessageTypeChoice.FILE and not self.content.lstrip().startswith('{'):
            return ''
        payload = self._parse_payload(self.content)
        return (payload.get('uri') or '').strip()

    def source_media_key(self):
        if self.media_resource_id:
            return self.media_resource.asset.source_key
        source_uri = self.source_media_uri()
        return urlparse(source_uri).path.lstrip('/') if source_uri else ''

    def jsonl(self, request: HttpRequest = None, include_deleted: bool = False, *, include_audio_transcript=False):
        viewer = self._viewer_from_request(request)
        is_mine = bool(viewer and viewer.pk == self.user_id)
        message_payload = self._payload_for_type(request=request)
        message_type = self.type
        if message_payload.get('kind') == 'weather_city_request':
            content = message_payload['text']
            if request is not None:
                request._varies_on_message_accept = True
            if request is not None and 'message-kinds=weather-city-request' in request.headers.get('Accept', ''):
                message_type = MessageTypeChoice.WEATHER_CITY_REQUEST
            else:
                message_type = MessageTypeChoice.SYSTEM
                message_payload.update(kind='system', event='weather_city_request', actor_user_id=self.user_id, actor_name=self.user.name)
        else:
            content = self.system_message_text(viewer) if self.type in (MessageTypeChoice.SYSTEM, MessageTypeChoice.OFFICIAL_NOTICE) else self.preview_text()
        min_client_version = self.MIN_CLIENT_VERSION_BY_TYPE.get(self.type)
        if self.type == MessageTypeChoice.CHRONELLE_INVITE and message_payload['calendar_invitation'].get('open_signup'):
            min_client_version = '2026.12.05.14'
        payload = dict(
            message_id=self.id,
            client_message_id=self.client_message_id if not self.is_anonymous or is_mine else None,
            user=self._dictify_user(),
            type=message_type,
            content=content,
            payload=message_payload,
            reply_to=self._reply_to_payload(request=request),
            mentions=[mention.user.tiny_json() for mention in self.chat_mentions.all()],
            created_at=self.created_at.timestamp(),
            submission_round=self.submission_round,
            submission_visible=bool(self.submission_visible_at or self.submission_round is None),
            min_client_version=min_client_version,
        )
        if self.is_anonymous:
            payload['is_mine'] = is_mine
        if include_deleted:
            payload['is_deleted'] = self.is_deleted
        if include_audio_transcript and viewer is not None and not self.is_deleted and self.type == MessageTypeChoice.AUDIO and self.media_resource_id:
            asset = self.media_resource.asset
            transcript = getattr(asset, 'audio_transcript', None) if asset.kind == MediaAsset.KIND_AUDIO else None
            if transcript is not None and transcript.status == AudioTranscriptStatusChoice.READY:
                payload['payload']['audio_transcript'] = transcript.jsonl(cached=True)
        if not self.is_deleted and not self.is_anonymous and self.appearance.get('record_shop'):
            payload['record_shop'] = self.appearance['record_shop']
        return payload

    @classmethod
    def index(cls, message_id):
        try:
            return cls.objects.get(id=message_id, is_deleted=False)
        except cls.DoesNotExist:
            raise MessageErrors.NOT_EXISTS

    @classmethod
    def _history_queryset(cls, chat, user):
        queryset = cls.visible_for_user(chat, user) if user is not None else cls.visible_in_chat(chat)
        return queryset.select_related(
            'user', 'reply_to', 'reply_to__user', 'media_resource__asset__audio_transcript', 'forward_bundle',
        ).prefetch_related('chat_mentions__user', 'forward_bundle__items__media_resource__asset')

    @classmethod
    def latest(cls, chat: Chat, limit: int, request: HttpRequest = None, user: User = None):
        messages = cls._history_queryset(chat, user).order_by('-id')[:limit]
        return [message.jsonl(request=request, include_audio_transcript=user is not None) for message in messages]

    @classmethod
    def older(cls, chat: Chat, message_id, limit: int, request: HttpRequest = None, user: User = None):
        messages = cls._history_queryset(chat, user).filter(id__lt=message_id).order_by('-id')[:limit]
        return [message.jsonl(request=request, include_audio_transcript=user is not None) for message in messages]

    @classmethod
    def newer(cls, chat: Chat, message_id, limit: int, request: HttpRequest = None, user: User = None):
        messages = cls._history_queryset(chat, user).filter(id__gt=message_id).order_by('id')[:limit]
        return [message.jsonl(request=request, include_audio_transcript=user is not None) for message in messages]

    @classmethod
    def search(cls, chat: Chat, user: User, keyword=None, message_type=None, before=None, limit=30, request=None):
        queryset = cls.visible_for_user(chat, user).exclude(
            type__in=(MessageTypeChoice.STICKER, MessageTypeChoice.SYSTEM),
        ).select_related('user', 'reply_to', 'reply_to__user', 'media_resource__asset', 'forward_bundle').prefetch_related('chat_mentions__user', 'forward_bundle__items__media_resource__asset')
        normalized_keyword = (keyword or '').strip()
        if normalized_keyword:
            queryset = queryset.filter(content__icontains=normalized_keyword)
        if message_type is not None:
            queryset = queryset.filter(type=message_type)
        total_count = queryset.count()
        if before is not None:
            queryset = queryset.filter(id__lt=before)
        messages = list(queryset.order_by('-id')[:limit + 1])
        has_more = len(messages) > limit
        messages = messages[:limit]
        return dict(
            items=[message.jsonl(request=request) for message in messages],
            total_count=total_count,
            has_more=has_more,
            next_before=messages[-1].id if has_more and messages else None,
        )

    @classmethod
    def calendar_days(cls, chat: Chat, user: User, year: int, month: int):
        base_tz = ZoneInfo('Asia/Shanghai')
        month_start = datetime.datetime(year, month, 1, tzinfo=base_tz)
        queryset = cls.visible_for_user(chat, user).exclude(
            type__in=(MessageTypeChoice.STICKER, MessageTypeChoice.SYSTEM),
        )
        bounds = queryset.aggregate(earliest=Min('created_at'), latest=Max('created_at'))
        leading_blanks = (month_start.weekday() + 1) % 7
        calendar_end = month_start + datetime.timedelta(days=42 - leading_blanks)
        rows = queryset.filter(
            created_at__gte=month_start,
            created_at__lt=calendar_end,
        ).order_by('created_at', 'id').values_list('id', 'created_at')
        days = {}
        for message_id, created_at in rows.iterator():
            day = timezone.localtime(created_at, base_tz).date().isoformat()
            days.setdefault(day, message_id)
        return dict(
            year=year,
            month=month,
            days=[dict(date=day, first_message_id=message_id) for day, message_id in days.items()],
            range=dict(
                earliest_date=timezone.localtime(bounds['earliest'], base_tz).date().isoformat() if bounds['earliest'] else None,
                latest_date=timezone.localtime(bounds['latest'], base_tz).date().isoformat() if bounds['latest'] else None,
            ),
        )

    @property
    def is_weather_city_request(self):
        return self.type == MessageTypeChoice.WEATHER_CITY_REQUEST or (
            self.type == MessageTypeChoice.SYSTEM and 'weather_city_request' in self.content
            and self._parse_payload(self.content).get('event') == 'weather_city_request'
        )

    def weather_city_request_text(self, viewer=None):
        recipient = self._parse_payload(self.content).get('weather_city_recipient_id')
        with override(getattr(viewer, 'language', None)):
            actor = _('Me') if getattr(viewer, 'pk', None) == self.user_id else self.user.name
            if getattr(viewer, 'pk', None) == recipient:
                return _('%(actor)s asked you to share your city') % dict(actor=actor)
            return _('%(actor)s asked for the city to use for chat weather') % dict(actor=actor)

    @property
    def is_protected_notice(self):
        return self.type in (MessageTypeChoice.OFFICIAL_NOTICE, MessageTypeChoice.SUBMISSION_INVITE) or (
            self.type == MessageTypeChoice.SYSTEM and not self.is_weather_city_request
        )

    def remove(self):
        if self.is_protected_notice or self.type == MessageTypeChoice.CHRONELLE_INVITE:
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        if self.is_deleted:
            return
        self.is_deleted = True
        self.save(update_fields=['is_deleted'])
        if self.type in (MessageTypeChoice.FLASH_IMAGE, MessageTypeChoice.FORWARD_BUNDLE):
            FlashImage.objects.filter(message_id=self.pk).update(pending_viewers=[])
        MessageEvent.record_recalled(self)
        if self.media_resource_id:
            self.media_resource.recalculate_reference_count()
        if self.forward_bundle_id:
            for resource_id in self.forward_bundle.items.exclude(media_resource__isnull=True).values_list('media_resource_id', flat=True).distinct():
                MediaResource.objects.get(id=resource_id).recalculate_reference_count()

    def hide_for(self, user: User):
        if self.is_protected_notice:
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        state, created = MessageUserState.objects.get_or_create(message=self, user=user)
        if created:
            MessageEvent.record_hidden(self, user)
        return state

    @classmethod
    def clear_for_user(cls, chat: Chat, user: User):
        if not chat.has_active_member(user):
            raise MessageErrors.NOT_A_MEMBER
        User.objects.select_for_update().get(id=user.id)
        messages = list(
            cls.visible_for_user(chat, user).exclude(retention_marks__user=user)
            .select_for_update()
            .only('id', 'chat_id')
        )
        if not messages:
            return 0
        hidden_at = timezone.now()
        MessageUserState.objects.bulk_create(
            [MessageUserState(message=message, user=user, hidden_at=hidden_at) for message in messages],
            ignore_conflicts=True,
        )
        MessageEvent.objects.bulk_create([
            MessageEvent(
                message=message,
                chat=chat,
                actor=user,
                target_user=user,
                type=MessageEventTypeChoice.HIDDEN,
                created_at=hidden_at,
            )
            for message in messages
        ])
        return len(messages)


class AudioTranscript(models.Model):
    live_receipt_id = models.CharField(max_length=32, null=True, blank=True, unique=True)
    STALE_AFTER = datetime.timedelta(minutes=2)

    asset = models.OneToOneField(
        'MediaAsset',
        on_delete=models.CASCADE,
        related_name='audio_transcript',
    )
    status = models.IntegerField(
        choices=AudioTranscriptStatusChoice.to_choices(),
        default=AudioTranscriptStatusChoice.PROCESSING,
    )
    text = models.TextField(blank=True, default='')
    provider_request_id = models.CharField(max_length=128, blank=True, default='')
    provider_error = models.CharField(max_length=255, blank=True, default='')
    started_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = 'objects'

    @classmethod
    def claim(cls, asset):
        now = timezone.now()
        with transaction.atomic():
            transcript, created = cls.objects.select_for_update().get_or_create(
                asset=asset,
                defaults={
                    'status': AudioTranscriptStatusChoice.PROCESSING,
                    'started_at': now,
                },
            )
            if created:
                return transcript, True
            if transcript.status == AudioTranscriptStatusChoice.READY:
                return transcript, False
            if (
                transcript.status == AudioTranscriptStatusChoice.PROCESSING
                and transcript.updated_at >= now - cls.STALE_AFTER
            ):
                return transcript, False
            transcript.status = AudioTranscriptStatusChoice.PROCESSING
            transcript.provider_error = ''
            transcript.started_at = now
            transcript.completed_at = None
            transcript.save(update_fields=[
                'status',
                'provider_error',
                'started_at',
                'completed_at',
                'updated_at',
            ])
            return transcript, True

    def mark_ready(self, text, request_id=''):
        self.status = AudioTranscriptStatusChoice.READY
        self.text = str(text or '').strip()
        self.provider_request_id = str(request_id or '')[:128]
        self.provider_error = ''
        self.completed_at = timezone.now()
        self.save(update_fields=[
            'status',
            'text',
            'provider_request_id',
            'provider_error',
            'completed_at',
            'updated_at',
        ])

    def mark_failed(self, error, request_id=''):
        self.status = AudioTranscriptStatusChoice.FAILED
        self.provider_request_id = str(request_id or '')[:128]
        self.provider_error = str(error or '')[:255]
        self.completed_at = timezone.now()
        self.save(update_fields=[
            'status',
            'provider_request_id',
            'provider_error',
            'completed_at',
            'updated_at',
        ])

    def jsonl(self, *, cached=False):
        status = {
            AudioTranscriptStatusChoice.PROCESSING: 'processing',
            AudioTranscriptStatusChoice.READY: 'ready',
            AudioTranscriptStatusChoice.FAILED: 'failed',
        }[self.status]
        return {
            'status': status,
            'text': self.text if self.status == AudioTranscriptStatusChoice.READY else '',
            'cached': bool(cached and self.status == AudioTranscriptStatusChoice.READY),
        }


class FlashImage(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='flash_images')
    position = models.SmallIntegerField(default=-1, db_default=-1)
    pixels = models.BinaryField()
    storage_key = models.CharField(max_length=128, blank=True, default='', db_default='')
    thumbnail = models.CharField(max_length=1500, blank=True, default='', db_default='')
    pending_viewers = models.JSONField(default=list)
    viewed_users = models.JSONField(null=True, blank=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'position'], name='flash_image_delivery_position')]


class MessageCopy(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='copies')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='message_copies')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'user'], name='message_copy_user_unique')]


class MessageUserState(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='hidden_states')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='hidden_message_states')
    hidden_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['message', 'user'], name='message_user_hidden_unique'),
        ]


class MessageRetention(models.Model):
    """Private cleanup protection, independent of shared conversation pins."""
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='retention_marks')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'message'], name='message_retention_user_unique')]


class MessageHistoryRecovery(models.Model):
    VIP_LIMIT = 6

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='message_history_recoveries')
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='message_history_recoveries')
    restored_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    @classmethod
    def allowance_for(cls, user):
        if not user.verified:
            return 0
        return cls.VIP_LIMIT if user.is_permanent_vip else 1

    @classmethod
    def status_for(cls, chat, user):
        limit = cls.allowance_for(user)
        used = cls.objects.filter(user=user).count()
        hidden_count = MessageUserState.objects.filter(
            user=user,
            message__chat=chat,
            message__is_deleted=False,
        ).count()
        return dict(
            eligible=limit > 0,
            has_password=user.has_password,
            limit=limit,
            used=used,
            remaining=max(0, limit - used),
            hidden_count=hidden_count,
            can_restore=limit > used and hidden_count > 0 and user.has_password,
        )

    @classmethod
    def restore(cls, chat, user, password):
        if not chat.has_active_member(user):
            raise MessageErrors.NOT_A_MEMBER
        with transaction.atomic():
            locked_user = User.objects.select_for_update().get(id=user.id)
            if not locked_user.has_password:
                raise UserErrors.PASSWORD_NOT_SET
            if not function.verify_password(password, locked_user.salt, locked_user.password):
                raise UserErrors.PASSWORD_ERROR
            status = cls.status_for(chat, locked_user)
            if not status['eligible']:
                raise MessageErrors.HISTORY_RECOVERY_VERIFICATION_REQUIRED
            if status['remaining'] <= 0:
                raise MessageErrors.HISTORY_RECOVERY_LIMIT_REACHED
            states = list(
                MessageUserState.objects.select_for_update()
                .select_related('message')
                .filter(user=user, message__chat=chat, message__is_deleted=False)
            )
            if not states:
                raise MessageErrors.HISTORY_RECOVERY_EMPTY
            restored_at = timezone.now()
            MessageEvent.objects.bulk_create([
                MessageEvent(
                    message=state.message,
                    chat=chat,
                    actor=user,
                    target_user=user,
                    type=MessageEventTypeChoice.RESTORED,
                    created_at=restored_at,
                )
                for state in states
            ])
            restored_count = len(states)
            MessageUserState.objects.filter(id__in=[state.id for state in states]).delete()
            cls.objects.create(user=locked_user, chat=chat, restored_count=restored_count)
        result = cls.status_for(chat, user)
        result['restored_count'] = restored_count
        return result


class MessageEvent(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='sync_events')
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='message_events')
    actor = models.ForeignKey(User, on_delete=models.CASCADE, related_name='message_events')
    target_user = models.ForeignKey(User, null=True, blank=True, on_delete=models.CASCADE, related_name='targeted_message_events')
    type = models.IntegerField(choices=MessageEventTypeChoice.to_choices())
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    @classmethod
    def record_created(cls, message):
        return cls.objects.create(message=message, chat=message.chat, actor=message.user, type=MessageEventTypeChoice.CREATED)

    @classmethod
    def record_hidden(cls, message, user):
        return cls.objects.create(message=message, chat=message.chat, actor=user, target_user=user, type=MessageEventTypeChoice.HIDDEN)

    @classmethod
    def record_recalled(cls, message):
        return cls.objects.create(message=message, chat=message.chat, actor=message.user, type=MessageEventTypeChoice.RECALLED)

    @classmethod
    def record_released(cls, message):
        return cls.objects.create(message=message, chat=message.chat, actor=message.user, type=MessageEventTypeChoice.RELEASED)

    @classmethod
    def visible_for_user(cls, user: User):
        chat_ids = [chat.id for chat in Chat.get_user_chats(user)]
        chat_ids.extend(chat.id for chat in Chat.get_user_chats(user, purpose=ChatPurposeChoice.SUBMISSION, submission_role='author'))
        chat_ids.extend(chat.id for chat in Chat.get_user_chats(user, purpose=ChatPurposeChoice.SUBMISSION, submission_role='reviewer'))
        return cls.objects.filter(Q(target_user=user) | Q(target_user__isnull=True, chat_id__in=chat_ids))

    @classmethod
    def sync_baseline_for_user(cls, user: User):
        latest_event_id = cls.visible_for_user(user).order_by('-id').values_list('id', flat=True).first()
        return dict(next_after=latest_event_id or 0)

    @classmethod
    def sync_for_user(cls, user: User, after: int, limit: int, request: HttpRequest = None):
        from Chat.models import ChatReadState, ChatUserPreference

        rows = list(
            cls.visible_for_user(user)
            .select_related('chat', 'message', 'message__user', 'message__reply_to', 'message__reply_to__user',
                            'message__media_resource__asset__audio_transcript')
            .prefetch_related('message__chat_mentions__user')
            .filter(id__gt=after)
            .order_by('id')[:limit + 1]
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        events = []
        names = {
            MessageEventTypeChoice.CREATED: 'message.created',
            MessageEventTypeChoice.HIDDEN: 'message.hidden',
            MessageEventTypeChoice.RECALLED: 'message.recalled',
            MessageEventTypeChoice.RESTORED: 'message.restored',
            MessageEventTypeChoice.RELEASED: 'message.created',
            MessageEventTypeChoice.UPDATED: 'message.updated',
        }
        visible_created_message_ids = set()
        created_rows_by_chat = {}
        for row in rows:
            if row.type in (MessageEventTypeChoice.CREATED, MessageEventTypeChoice.RESTORED, MessageEventTypeChoice.RELEASED, MessageEventTypeChoice.UPDATED):
                created_rows_by_chat.setdefault(row.chat_id, []).append(row.message_id)
        for chat_id, message_ids in created_rows_by_chat.items():
            chat = next(row.chat for row in rows if row.chat_id == chat_id)
            visible_created_message_ids.update(
                Message.visible_for_user(chat, user).filter(id__in=message_ids).values_list('id', flat=True)
            )

        for row in rows:
            event = dict(event_id=row.id, type=names[row.type], chat_id=row.chat_id, message_id=row.message_id)
            if row.type in (MessageEventTypeChoice.CREATED, MessageEventTypeChoice.RESTORED, MessageEventTypeChoice.RELEASED, MessageEventTypeChoice.UPDATED) and not row.message.is_deleted:
                if row.message_id in visible_created_message_ids and not MessageUserState.objects.filter(message=row.message, user=user).exists():
                    event['message'] = row.message.jsonl(request=request, include_audio_transcript=True)
                    event['message']['mentioned_me'] = row.message.chat_mentions.filter(user=user).exists()
            events.append(event)

        affected_chats = {row.chat_id: row.chat for row in rows}
        muted_badge_chat_ids = set(
            ChatUserPreference.objects.filter(
                user=user,
                chat_id__in=affected_chats,
                unread_badge_muted=True,
            ).values_list('chat_id', flat=True)
        )
        read_states = {
            state.chat_id: state
            for state in ChatReadState.objects.filter(user=user, chat_id__in=affected_chats)
        }
        chat_states = [
            dict(
                unread_badge_muted=chat_id in muted_badge_chat_ids,
                **(read_states.get(chat_id) or ChatReadState()).snapshot(chat, user),
            )
            for chat_id, chat in affected_chats.items()
        ]
        return dict(
            events=events,
            chat_states=chat_states,
            has_more=has_more,
            next_after=rows[-1].id if rows else after,
        )


class PinnedMessage(models.Model):
    MAX_PER_CHAT = 20
    GROUP_MEMBER_LIMIT = 3
    GROUP_OWNER_LIMIT = 20
    VIP_LIMIT = 100

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='pinned_messages')
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='pins')
    pinned_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='pinned_messages')
    pinned_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-pinned_at']
        constraints = [
            models.UniqueConstraint(fields=['message', 'pinned_by'], name='unique_message_pin_user'),
        ]

    @classmethod
    def require_manage_permission(cls, chat, user):
        if not chat.has_active_member(user):
            raise MessageErrors.NOT_A_MEMBER

    @classmethod
    def pin(cls, message, user):
        if message.is_protected_notice:
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        chat = message.chat
        with transaction.atomic():
            if chat.group:
                member = ChatMember.objects.select_for_update().filter(
                    chat=chat, user=user, status=ChatMemberStatusChoice.ACTIVE,
                ).first()
                if member is None:
                    raise MessageErrors.NOT_A_MEMBER
            else:
                # Both participants count against the same quota.
                Chat.objects.select_for_update().only('id').get(pk=chat.pk)
                cls.require_manage_permission(chat, user)

            if message.is_weather_city_request and not Message.objects.filter(pk=message.pk, is_deleted=False).exists():
                raise MessageErrors.NOT_EXISTS
            existing = cls.objects.filter(message=message, pinned_by=user).first()
            if existing is not None:
                return existing
            if chat.group:
                owner = member.role == ChatMemberRoleChoice.OWNER
                owner_limit = cls.VIP_LIMIT if user.is_permanent_vip else cls.GROUP_OWNER_LIMIT
                limit = owner_limit if owner else cls.GROUP_MEMBER_LIMIT
                count = cls.objects.filter(
                    chat=chat, pinned_by=user, message__is_deleted=False,
                ).count()
                if count >= limit:
                    if owner:
                        raise MessageErrors.PIN_OWNER_LIMIT_REACHED(limit=limit)
                    raise MessageErrors.PIN_MEMBER_LIMIT_REACHED
            else:
                has_vip = chat.chat_members.filter(
                    status=ChatMemberStatusChoice.ACTIVE, user__is_permanent_vip=True, user__is_deleted=False,
                ).exists()
                limit = cls.VIP_LIMIT if has_vip else cls.MAX_PER_CHAT
                count = cls.objects.filter(
                    chat=chat, message__is_deleted=False,
                ).values('message_id').distinct().count()
                if count >= limit and not cls.objects.filter(message=message).exists():
                    raise MessageErrors.PIN_LIMIT_REACHED(limit=limit)
            pin, created = cls.objects.get_or_create(
                message=message,
                pinned_by=user,
                defaults={'chat': message.chat},
            )
        if created:
            user.award_growth('explore:pin_message')
            Message.create_system(
                message.chat,
                user,
                'message_pinned',
                target_message_id=message.id,
            )
        return pin

    @classmethod
    def unpin(cls, message, user):
        if message.is_protected_notice:
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        cls.require_manage_permission(message.chat, user)
        pins = cls.objects.filter(message=message)
        if not (message.chat.group and message.chat.is_owner(user)):
            pins = pins.filter(pinned_by=user)
        deleted, _details = pins.delete()
        if deleted:
            Message.create_system(
                message.chat,
                user,
                'message_unpinned',
                target_message_id=message.id,
            )

    @classmethod
    def list_for_chat(cls, chat, user=None):
        rows = cls.objects.filter(
            chat=chat,
            message__is_deleted=False,
        ).select_related('message', 'message__user', 'pinned_by').order_by('-pinned_at')
        if user is not None:
            visible_message_ids = Message.visible_for_user(chat, user).values_list('id', flat=True)
            rows = rows.filter(message_id__in=visible_message_ids)
        return cls.aggregate_rows(rows, limit=None)

    @classmethod
    def aggregate_for_message(cls, message):
        rows = cls.objects.filter(
            message=message,
            message__is_deleted=False,
        ).select_related('message', 'message__user', 'pinned_by').order_by('-pinned_at')
        aggregated = cls.aggregate_rows(rows, limit=1)
        return aggregated[0] if aggregated else None

    @classmethod
    def aggregate_rows(cls, rows, limit):
        grouped = {}
        for pin in rows:
            if pin.message_id not in grouped:
                if limit is not None and len(grouped) >= limit:
                    continue
                grouped[pin.message_id] = dict(
                    pin_id=pin.id,
                    message=pin.message,
                    pinned_by_users=[],
                    pinned_at=pin.pinned_at,
                )
            grouped[pin.message_id]['pinned_by_users'].append(pin.pinned_by)
        return list(grouped.values())

    @classmethod
    def aggregate_json(cls, payload, request=None):
        return dict(
            pin_id=payload['pin_id'],
            message=payload['message'].jsonl(request=request),
            pinned_by_users=[user.tiny_json() for user in payload['pinned_by_users']],
            pinned_at=payload['pinned_at'].timestamp(),
        )


class MediaAsset(models.Model):
    KIND_IMAGE = 0
    KIND_VIDEO = 1
    KIND_AUDIO = 2
    KIND_FILE = 3
    STATUS_PENDING = 0
    STATUS_READY = 1
    STATUS_FAILED = 2
    TRANSCODE_NONE = 0
    TRANSCODE_PENDING = 1
    TRANSCODE_READY = 2
    TRANSCODE_FAILED = 3
    GEOCODING_PENDING = 0
    GEOCODING_READY = 1
    GEOCODING_FAILED = 2
    GEOCODING_UNAVAILABLE = 3
    _FETCHING_IDS = set()
    _FETCHING_LOCK = threading.Lock()

    source_key = models.CharField(max_length=255, unique=True)
    source_uri = models.CharField(max_length=500)
    original_key = models.CharField(max_length=255, blank=True, default='')
    original_uri = models.CharField(max_length=500, blank=True, default='')
    original_file_size = models.BigIntegerField(null=True, blank=True)
    transcode_attempts = models.PositiveSmallIntegerField(default=0)
    playback_key = models.CharField(max_length=255, blank=True, default='')
    playback_uri = models.CharField(max_length=500, blank=True, default='')
    transcode_status = models.IntegerField(default=TRANSCODE_NONE, db_index=True)
    transcode_persistent_id = models.CharField(max_length=128, blank=True, default='')
    transcode_error = models.CharField(max_length=500, blank=True, default='')
    transcoded_at = models.DateTimeField(null=True, blank=True, db_index=True)
    original_deleted_at = models.DateTimeField(null=True, blank=True)
    blob_slug = models.CharField(max_length=32, unique=True, db_index=True, default=generate_media_blob_slug)
    kind = models.IntegerField(db_index=True)
    content_hash = models.CharField(max_length=64, null=True, blank=True, unique=True)
    mime_type = models.CharField(max_length=100, blank=True, default='')
    status = models.IntegerField(default=STATUS_PENDING, db_index=True)
    raw_metadata = models.JSONField(default=dict, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    file_size = models.BigIntegerField(null=True, blank=True)
    pixel_width = models.PositiveIntegerField(null=True, blank=True)
    pixel_height = models.PositiveIntegerField(null=True, blank=True)
    frame_rate = models.FloatField(null=True, blank=True)
    bit_rate = models.BigIntegerField(null=True, blank=True)
    video_codec = models.CharField(max_length=64, blank=True, default='')
    audio_codec = models.CharField(max_length=64, blank=True, default='')
    make = models.CharField(max_length=255, blank=True, default='')
    model = models.CharField(max_length=255, blank=True, default='')
    lens_model = models.CharField(max_length=255, blank=True, default='')
    software = models.CharField(max_length=255, blank=True, default='')
    taken_at = models.DateTimeField(null=True, blank=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    address = models.CharField(max_length=500, blank=True, default='')
    geocoding_provider = models.CharField(max_length=32, blank=True, default='')
    geocoding_status = models.IntegerField(default=GEOCODING_PENDING, db_index=True)
    geocoding_error = models.CharField(max_length=500, blank=True, default='')
    error = models.CharField(max_length=500, blank=True, default='')
    detail_metadata_checked_at = models.DateTimeField(null=True, blank=True)
    detail_metadata_error = models.CharField(max_length=500, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    @classmethod
    def kind_for_name(cls, kind):
        return {'image': cls.KIND_IMAGE, 'video': cls.KIND_VIDEO, 'audio': cls.KIND_AUDIO, 'file': cls.KIND_FILE}[kind]

    def delivery_path(self, path, thumbnail=False):
        if self.kind == self.KIND_IMAGE and not thumbnail:
            return f'{path}/display'
        if self.kind == self.KIND_VIDEO and self.transcode_status == self.TRANSCODE_READY:
            return f'{path}?variant=playback'
        return path

    def delivery_uri(self):
        from utils.qiniu import build_message_image_display_uri
        if self.kind == self.KIND_IMAGE:
            return build_message_image_display_uri(self.source_uri, self.mime_type)
        return sign_private_download_url(self.source_uri)

    @classmethod
    def queue(cls, source_key, source_uri, kind, mime_type=None, duration_seconds=None, file_size=None, content_hash=None):
        normalized_uri = str(source_uri or '').strip()
        normalized_key = urlparse(str(source_key or '').strip()).path.lstrip('/')
        if not normalized_key:
            normalized_key = urlparse(normalized_uri).path.lstrip('/')
        if not normalized_key or not normalized_uri:
            raise ValueError('media source key and URI are required')
        normalized_hash = str(content_hash or '').strip().lower() or None
        if normalized_hash:
            duplicate = cls.find_duplicate(normalized_hash, file_size=file_size)
            if duplicate is not None:
                cls._promote_kind(duplicate, kind)
                cls.ensure_video_transcode(duplicate)
                return duplicate
        try:
            metadata, _created = cls.objects.get_or_create(
                source_key=normalized_key,
                defaults=dict(
                    source_uri=normalized_uri, kind=kind,
                    mime_type=str(mime_type or '')[:100],
                    duration_seconds=duration_seconds, file_size=file_size,
                    status=cls.STATUS_PENDING if kind in {cls.KIND_IMAGE, cls.KIND_VIDEO} else cls.STATUS_READY,
                    geocoding_status=cls.GEOCODING_PENDING if kind in {cls.KIND_IMAGE, cls.KIND_VIDEO} else cls.GEOCODING_UNAVAILABLE,
                    content_hash=normalized_hash,
                ),
            )
        except IntegrityError:
            metadata = cls.objects.filter(source_key=normalized_key).first()
            if metadata is None and normalized_hash:
                metadata = cls.find_duplicate(normalized_hash, file_size=file_size)
            if metadata is None:
                raise
        updates = []
        if metadata.source_uri != normalized_uri:
            metadata.source_uri = normalized_uri
            updates.append('source_uri')
        if metadata.kind != kind:
            metadata.kind = kind
            updates.append('kind')
        for field, value in (
            ('mime_type', str(mime_type or '')[:100]),
            ('duration_seconds', duration_seconds), ('file_size', file_size),
            ('content_hash', normalized_hash),
        ):
            if value not in (None, '') and getattr(metadata, field) != value:
                setattr(metadata, field, value)
                updates.append(field)
        if updates:
            metadata.save(update_fields=[*updates, 'updated_at'])
        if kind in {cls.KIND_IMAGE, cls.KIND_VIDEO}:
            transaction.on_commit(lambda: cls.fetch_async(metadata.id))
        if kind == cls.KIND_VIDEO and metadata.transcode_status == cls.TRANSCODE_NONE:
            transaction.on_commit(lambda: cls.queue_video_transcode(metadata.id))
        return metadata

    @classmethod
    def queue_video_transcode(cls, asset_id):
        from Message.video_transcode import submit_video_transcode
        threading.Thread(target=submit_video_transcode, args=(asset_id,), daemon=True).start()

    @classmethod
    def ensure_video_transcode(cls, asset):
        if asset.kind == cls.KIND_VIDEO and asset.transcode_status in {cls.TRANSCODE_NONE, cls.TRANSCODE_FAILED} and asset.transcode_attempts < 3:
            transaction.on_commit(lambda: cls.queue_video_transcode(asset.id))

    @classmethod
    def _promote_kind(cls, asset, requested_kind):
        """Keep one physical object while retaining the richest metadata parser."""
        priority = {
            cls.KIND_FILE: 0,
            cls.KIND_AUDIO: 1,
            cls.KIND_IMAGE: 2,
            cls.KIND_VIDEO: 2,
        }
        if priority.get(requested_kind, 0) <= priority.get(asset.kind, 0):
            return asset
        asset.kind = requested_kind
        asset.status = cls.STATUS_PENDING if requested_kind in {cls.KIND_IMAGE, cls.KIND_VIDEO} else cls.STATUS_READY
        asset.geocoding_status = (
            cls.GEOCODING_PENDING
            if requested_kind in {cls.KIND_IMAGE, cls.KIND_VIDEO}
            else cls.GEOCODING_UNAVAILABLE
        )
        asset.save(update_fields=['kind', 'status', 'geocoding_status', 'updated_at'])
        if requested_kind in {cls.KIND_IMAGE, cls.KIND_VIDEO}:
            transaction.on_commit(lambda: cls.fetch_async(asset.id))
        return asset

    @classmethod
    def find_duplicate(cls, content_hash, file_size=None):
        normalized_hash = str(content_hash or '').strip().lower()
        if len(normalized_hash) != 64:
            return None
        queryset = cls.objects.filter(content_hash=normalized_hash)
        if file_size is not None:
            queryset = queryset.filter(Q(file_size=int(file_size)) | Q(original_file_size=int(file_size))
                | Q(transcode_status=cls.TRANSCODE_READY, original_file_size__isnull=True))
        return queryset.order_by('-id').first()

    @classmethod
    def fetch_async(cls, metadata_id):
        with cls._FETCHING_LOCK:
            if metadata_id in cls._FETCHING_IDS:
                return
            cls._FETCHING_IDS.add(metadata_id)
        threading.Thread(target=cls.refresh_by_id, args=(metadata_id,), daemon=True).start()

    @classmethod
    def refresh_by_id(cls, metadata_id):
        close_old_connections()
        try:
            metadata = cls.objects.get(id=metadata_id)
            cls.refresh(metadata)
        finally:
            with cls._FETCHING_LOCK:
                cls._FETCHING_IDS.discard(metadata_id)
            close_old_connections()

    @classmethod
    def refresh(cls, metadata, geocode=True):
        from Message.image_metadata import fetch_qiniu_exif, fetch_qiniu_image_info, parse_exif, parse_image_info
        from Message.video_metadata import fetch_qiniu_avinfo, parse_avinfo

        previous_coordinates = (metadata.latitude, metadata.longitude)
        previous_address = metadata.address
        previous_provider = metadata.geocoding_provider
        detail_metadata_error = ''
        try:
            if metadata.kind == cls.KIND_IMAGE:
                properties = parse_image_info(fetch_qiniu_image_info(metadata.source_uri))
                try:
                    raw_metadata = fetch_qiniu_exif(metadata.source_uri)
                except Exception as error:
                    raw_metadata = {}
                    detail_metadata_error = str(error)[:500]
                properties.update(parse_exif(raw_metadata))
            elif metadata.kind == cls.KIND_VIDEO:
                raw_metadata = fetch_qiniu_avinfo(metadata.source_uri)
                properties = parse_avinfo(raw_metadata)
            else:
                raise ValueError('unsupported media metadata kind')
            for field, value in properties.items():
                setattr(metadata, field, value)
            metadata.raw_metadata = raw_metadata
            metadata.detail_metadata_checked_at = timezone.now()
            metadata.detail_metadata_error = detail_metadata_error
            metadata.status = cls.STATUS_READY
            metadata.error = ''
            coordinates = (metadata.latitude, metadata.longitude)
            has_coordinates = all(value is not None for value in coordinates)
            if has_coordinates and coordinates == previous_coordinates and previous_address:
                metadata.address = previous_address
                metadata.geocoding_provider = previous_provider
                metadata.geocoding_status = cls.GEOCODING_READY
            elif has_coordinates:
                metadata.address = ''
                metadata.geocoding_provider = ''
                metadata.geocoding_status = cls.GEOCODING_PENDING
            else:
                metadata.address = ''
                metadata.geocoding_provider = ''
                metadata.geocoding_status = cls.GEOCODING_UNAVAILABLE
            metadata.geocoding_error = ''
            # Metadata is fetched concurrently with transcoding. Never write a
            # stale full model back over the job status or its playback source.
            with transaction.atomic():
                current = cls.objects.select_for_update().get(pk=metadata.pk)
                if current.source_key != metadata.source_key:
                    return current
                metadata.save(update_fields=[*properties.keys(), 'raw_metadata', 'detail_metadata_checked_at',
                    'detail_metadata_error', 'status', 'error', 'address', 'geocoding_provider',
                    'geocoding_status', 'geocoding_error', 'updated_at'])
        except Exception as error:
            metadata.status = cls.STATUS_FAILED
            metadata.error = str(error)[:500]
            metadata.save(update_fields=['status', 'error', 'updated_at'])
            return metadata

        if geocode and metadata.geocoding_status == cls.GEOCODING_PENDING:
            cls.refresh_geocoding(metadata)
        return metadata

    @classmethod
    def refresh_geocoding(cls, metadata):
        from Message.image_metadata import reverse_geocode

        if metadata.latitude is None or metadata.longitude is None:
            metadata.geocoding_status = cls.GEOCODING_UNAVAILABLE
            metadata.geocoding_error = ''
        else:
            try:
                cached = cls.objects.filter(
                    latitude=metadata.latitude,
                    longitude=metadata.longitude,
                ).exclude(id=metadata.id).exclude(address='').values('address', 'geocoding_provider').first()
                if cached:
                    metadata.address = cached['address']
                    metadata.geocoding_provider = cached['geocoding_provider']
                else:
                    metadata.address, metadata.geocoding_provider = reverse_geocode(
                        metadata.latitude,
                        metadata.longitude,
                    )
                metadata.geocoding_status = cls.GEOCODING_READY
                metadata.geocoding_error = ''
            except Exception as error:
                metadata.geocoding_status = cls.GEOCODING_FAILED
                metadata.geocoding_error = str(error)[:500]
        metadata.save(update_fields=[
            'address', 'geocoding_provider', 'geocoding_status', 'geocoding_error', 'updated_at',
        ])
        return metadata

    def jsonl(self):
        from Message.image_metadata import parse_exposure
        return dict(
            **(parse_exposure(self.raw_metadata) if self.kind == self.KIND_IMAGE else {}),
            status=self.status,
            duration_seconds=self.duration_seconds,
            file_size=self.file_size,
            pixel_width=self.pixel_width,
            pixel_height=self.pixel_height,
            frame_rate=self.frame_rate,
            bit_rate=self.bit_rate,
            video_codec=self.video_codec,
            audio_codec=self.audio_codec,
            make=self.make,
            model=self.model,
            lens_model=self.lens_model,
            software=self.software,
            taken_at=self.taken_at.timestamp() if self.taken_at else None,
            latitude=self.latitude,
            longitude=self.longitude,
            address=self.address,
            geocoding_provider=self.geocoding_provider,
            geocoding_status=self.geocoding_status,
            detail_metadata_checked_at=self.detail_metadata_checked_at.timestamp() if self.detail_metadata_checked_at else None,
            detail_metadata_error=self.detail_metadata_error,
        )


class MediaResource(models.Model):
    STORAGE_LIMIT_BYTES = 1024 * 1024 * 1024

    asset = models.ForeignKey(MediaAsset, on_delete=models.PROTECT, related_name='resources')
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='media_resources')
    kind = models.IntegerField(db_index=True)
    file_name = models.CharField(max_length=180, blank=True, default='')
    library_active = models.BooleanField(default=True, db_index=True)
    reference_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['owner', 'asset', 'kind', 'file_name'],
                name='media_resource_owner_asset_kind_name_unique',
            ),
        ]

    @classmethod
    def acquire(cls, owner, asset, kind, file_name=None):
        MediaAsset._promote_kind(asset, kind)
        MediaAsset.ensure_video_transcode(asset)
        normalized_name = os.path.basename(str(file_name or '').strip())[:180]
        resource, _created = cls.objects.get_or_create(
            owner=owner,
            asset=asset,
            kind=kind,
            file_name=normalized_name,
            defaults={'library_active': True},
        )
        if not resource.library_active:
            resource.library_active = True
            resource.save(update_fields=['library_active'])
        return resource

    def clone_for(self, user):
        return type(self).acquire(user, self.asset, self.kind, self.file_name)

    def can_be_used_by(self, user):
        return self.owner_id == user.id

    @staticmethod
    def available_reference_q():
        return (
            Q(messages__is_deleted=False)
            | Q(forward_items__bundle__messages__is_deleted=False)
            | Q(welcome_templates__isnull=False)
        )

    @classmethod
    def quota_for(cls, user):
        from django.db.models import Sum
        asset_ids = cls.objects.filter(
            owner=user,
            library_active=True,
            kind__in=(MediaAsset.KIND_VIDEO, MediaAsset.KIND_FILE),
        ).values_list('asset_id', flat=True).distinct()
        used = MediaAsset.objects.filter(id__in=asset_ids).aggregate(total=Sum('file_size'))['total'] or 0
        return dict(
            limit=cls.STORAGE_LIMIT_BYTES,
            used=int(used),
            remaining=max(0, cls.STORAGE_LIMIT_BYTES - int(used)),
        )

    @classmethod
    def require_capacity(cls, user, file_size, asset=None):
        if asset is not None and cls.objects.filter(
            owner=user,
            asset=asset,
            library_active=True,
            kind__in=(MediaAsset.KIND_VIDEO, MediaAsset.KIND_FILE),
        ).exists():
            return
        requested = max(0, int(file_size or 0))
        if requested > cls.quota_for(user)['remaining']:
            raise MessageErrors.MEDIA_STORAGE_EXCEEDED

    def recalculate_reference_count(self):
        count = self.messages.filter(is_deleted=False).count()
        count += self.forward_items.filter(bundle__messages__is_deleted=False).count()
        count += self.welcome_templates.count()
        count += self.research_resources.count()
        count += self.research_evidence.count()
        if self.reference_count != count:
            type(self).objects.filter(id=self.id).update(reference_count=count)
            self.reference_count = count
        return count

    def resource_jsonl(self, request=None):
        path = reverse('message blob', kwargs={'blob_slug': self.asset.blob_slug})
        thumbnail_path = reverse('message blob thumbnail', kwargs={'blob_slug': self.asset.blob_slug})
        path = self.asset.delivery_path(path)
        thumbnail_path = self.asset.delivery_path(thumbnail_path, thumbnail=True)
        return dict(
            resource_id=self.id,
            kind={MediaAsset.KIND_IMAGE: 'image', MediaAsset.KIND_VIDEO: 'video', MediaAsset.KIND_AUDIO: 'audio', MediaAsset.KIND_FILE: 'file'}.get(self.kind),
            uri=request.build_absolute_uri(path) if request is not None else path,
            thumbnail_uri=(request.build_absolute_uri(thumbnail_path) if request is not None else thumbnail_path) if self.kind in {MediaAsset.KIND_IMAGE, MediaAsset.KIND_VIDEO} else None,
            mime_type=self.asset.mime_type,
            file_name=self.file_name,
            file_size=self.asset.file_size or 0,
            duration_seconds=self.asset.duration_seconds,
            pixel_width=self.asset.pixel_width,
            pixel_height=self.asset.pixel_height,
            metadata=self.asset.jsonl() if self.kind in {MediaAsset.KIND_IMAGE, MediaAsset.KIND_VIDEO} else None,
            reference_count=self.recalculate_reference_count(),
            status=self.asset.status,
            created_at=self.asset.created_at.timestamp(),
        )


class WelcomeMessageTemplate(models.Model):
    REGULAR_LIMIT = 3
    PRIVILEGED_LIMIT = 10
    ALLOWED_TYPES = {
        MessageTypeChoice.TEXT,
        MessageTypeChoice.IMAGE,
        MessageTypeChoice.FILE,
        MessageTypeChoice.VIDEO,
        MessageTypeChoice.AUDIO,
        MessageTypeChoice.STICKER,
    }

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='welcome_message_templates')
    position = models.PositiveSmallIntegerField(default=0)
    type = models.IntegerField(choices=MessageTypeChoice.to_choices())
    content = models.CharField(max_length=MessageValidator.MAX_CONTENT_LENGTH, blank=True, default='')
    media_resource = models.ForeignKey(
        MediaResource,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='welcome_templates',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [
            models.UniqueConstraint(fields=['user', 'position'], name='welcome_template_unique_position'),
        ]

    @classmethod
    def limit_for(cls, user):
        return cls.PRIVILEGED_LIMIT if user.is_official or user.is_permanent_vip else cls.REGULAR_LIMIT

    @classmethod
    def _normalize_item(cls, user, item):
        from User.validators import UserErrors

        if not isinstance(item, dict):
            raise UserErrors.WELCOME_MESSAGES_INVALID
        try:
            message_type = int(item.get('type'))
        except (TypeError, ValueError):
            raise UserErrors.WELCOME_MESSAGES_INVALID
        if message_type not in cls.ALLOWED_TYPES:
            raise UserErrors.WELCOME_MESSAGES_INVALID

        resource = None
        if message_type in Message.MEDIA_KIND_BY_TYPE:
            try:
                resource_id = int(item.get('resource_id'))
            except (TypeError, ValueError):
                raise UserErrors.WELCOME_MESSAGES_INVALID
            resource = MediaResource.objects.select_related('asset').filter(
                id=resource_id,
                owner=user,
                library_active=True,
            ).first()
            expected_kind = MediaAsset.kind_for_name(Message.MEDIA_KIND_BY_TYPE[message_type])
            if resource is None or resource.kind != expected_kind or resource.asset.status == MediaAsset.STATUS_FAILED:
                raise UserErrors.WELCOME_MESSAGES_INVALID
            content = ''
        else:
            try:
                content = Message.normalize_content(message_type, item.get('content') or '')
            except Exception as error:
                if error.__class__.__module__.startswith('smartdjango'):
                    raise
                raise UserErrors.WELCOME_MESSAGES_INVALID
            if message_type == MessageTypeChoice.STICKER:
                from Sticker.models import StickerAsset
                asset_id = Message._parse_payload(content).get('asset_id')
                if not StickerAsset.objects.filter(id=asset_id).exists():
                    raise UserErrors.WELCOME_MESSAGES_INVALID
        template_id = item.get('template_message_id')
        try:
            template_id = int(template_id) if template_id is not None else None
        except (TypeError, ValueError):
            raise UserErrors.WELCOME_MESSAGES_INVALID
        return dict(id=template_id, type=message_type, content=content, media_resource=resource)

    @classmethod
    def replace_for(cls, user, items):
        from User.validators import UserErrors

        user.require_capability('menu.profile.welcome')
        if not isinstance(items, list) or not items:
            raise UserErrors.WELCOME_MESSAGE_EMPTY
        if len(items) > cls.PRIVILEGED_LIMIT:
            raise UserErrors.WELCOME_MESSAGES_LIMIT
        normalized = [cls._normalize_item(user, item) for item in items]
        with transaction.atomic():
            current = list(cls.objects.select_for_update().filter(user=user).select_related('media_resource__asset'))
            limit = cls.limit_for(user)
            if len(current) > limit:
                current_by_id = {item.id: item for item in current}
                if len(normalized) >= len(current):
                    raise UserErrors.WELCOME_MESSAGES_DELETE_FIRST
                for item in normalized:
                    existing = current_by_id.get(item['id'])
                    if (
                        existing is None
                        or existing.type != item['type']
                        or existing.content != item['content']
                        or existing.media_resource_id != getattr(item['media_resource'], 'id', None)
                    ):
                        raise UserErrors.WELCOME_MESSAGES_DELETE_FIRST
            elif len(normalized) > limit:
                raise UserErrors.WELCOME_MESSAGES_LIMIT

            old_resources = {item.media_resource_id for item in current if item.media_resource_id}
            cls.objects.filter(user=user).delete()
            created = [
                cls.objects.create(
                    user=user,
                    position=position,
                    type=item['type'],
                    content=item['content'],
                    media_resource=item['media_resource'],
                )
                for position, item in enumerate(normalized)
            ]
            if cls.has_custom_for(user):
                user.award_growth('explore:welcome')
            new_resources = {item.media_resource_id for item in created if item.media_resource_id}
            for resource_id in old_resources | new_resources:
                MediaResource.objects.get(id=resource_id).recalculate_reference_count()
        return created

    def jsonl(self, request=None):
        transient = Message(
            user=self.user,
            type=self.type,
            content=self.content,
            media_resource=self.media_resource,
        )
        payload = transient._payload_for_type(request=request)
        return dict(
            template_message_id=self.id,
            type=self.type,
            content=transient.preview_text(),
            payload=payload,
            resource_id=self.media_resource_id,
            position=self.position,
        )

    @classmethod
    def ensure_default_for(cls, user):
        # A default is setup, not customization, and must not award growth.
        from User.models import User

        with transaction.atomic():
            User.objects.select_for_update().get(pk=user.pk)
            if not cls.objects.filter(user=user).exists():
                cls.objects.create(user=user, position=0, type=MessageTypeChoice.TEXT,
                                   content=User.default_welcome_message(user.space, user.role, user.language))

    @classmethod
    def first_text_for(cls, user):
        return cls.objects.filter(user=user, type=MessageTypeChoice.TEXT).values_list('content', flat=True).first() or ''

    @classmethod
    def has_custom_for(cls, user):
        from User.models import User

        defaults = {User.default_welcome_message(user.space, user.role, language).strip()
                    for language in ('zh-CN', 'en')}
        return any(kind != MessageTypeChoice.TEXT or bool(content.strip()) and content.strip() not in defaults
                   for kind, content in cls.objects.filter(user=user).values_list('type', 'content'))

    @classmethod
    def payload_for(cls, user, request=None):
        items = list(cls.objects.filter(user=user).select_related('user', 'media_resource__asset'))
        limit = cls.limit_for(user)
        return dict(
            welcome_message=next((item.content for item in items if item.type == MessageTypeChoice.TEXT), ''),
            messages=[item.jsonl(request=request) for item in items],
            max_messages=limit,
            can_add=len(items) < limit,
            delete_to_limit=max(0, len(items) - limit),
        )

    @classmethod
    def materialize_for(cls, sender, chat, event_key=None):
        templates = list(cls.objects.filter(user=sender).select_related('media_resource__asset'))
        messages = []
        for template in templates:
            resource = template.media_resource.clone_for(sender) if template.media_resource_id else None
            client_id = None
            if event_key and template.id:
                client_id = f'welcome:{event_key}:{template.id}'[:MessageValidator.MAX_CLIENT_MESSAGE_ID_LENGTH]
            message = Message.create(
                chat=chat,
                user=sender,
                message_type=template.type,
                content=template.content,
                client_message_id=client_id,
                media_resource=resource,
            )
            if getattr(message, '_was_created', True):
                messages.append(message)
        return messages


class ForwardBundle(models.Model):
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='forward_bundles')
    source_chat = models.ForeignKey(Chat, on_delete=models.SET_NULL, null=True, blank=True, related_name='forward_bundles')
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def create_from_messages(cls, messages, user, request=None, *, allow_flash=False):
        for message in messages:
            if message.type in (MessageTypeChoice.VOICE_CALL, MessageTypeChoice.CHRONELLE_INVITE) or (
                message.type == MessageTypeChoice.FLASH_IMAGE and (not allow_flash or message.user_id != user.pk)
            ):
                raise MessageErrors.FORWARD_UNSUPPORTED
        ordered = sorted(messages, key=lambda message: (message.created_at, message.id))
        source_chat = ordered[0].chat if ordered else None
        bundle = cls.objects.create(created_by=user, source_chat=source_chat)
        items = [
            ForwardBundleItem(
                bundle=bundle,
                position=position,
                original_message=message,
                media_resource=message.media_resource,
                message_type=message.type,
                author=message._dictify_user(),
                content=message.preview_text(),
                payload={} if message.type == MessageTypeChoice.FLASH_IMAGE else (
                    message._parse_payload(message.content) if message.type in (15, 16, 17, 18)
                    else message._payload_for_type(request=request) or {}
                ),
                sent_at=message.created_at,
            )
            for position, message in enumerate(ordered)
        ]
        ForwardBundleItem.objects.bulk_create(items)
        for resource_id in {item.media_resource_id for item in items if item.media_resource_id}:
            MediaResource.objects.get(id=resource_id).recalculate_reference_count()
        return bundle

    def jsonl(self, request=None, redact_identity=False, delivery=None):
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('items')
        bundle_items = prefetched if prefetched is not None else self.items.select_related('media_resource__asset').order_by('position')
        items = [item.jsonl(request=request) for item in bundle_items]
        viewer = Message._viewer_from_request(request)
        if delivery is not None and viewer is not None and any(item['type'] == MessageTypeChoice.FLASH_IMAGE for item in items):
            from Message.flash_images import delivery_payload
            photos = {photo.position: photo for photo in delivery.flash_images.defer('pixels', 'storage_key')}
            for item in items:
                if item['type'] == MessageTypeChoice.FLASH_IMAGE:
                    item['payload'] = delivery_payload(delivery, viewer, photos.get(item['position']))
        first_person_user_id = self.created_by_id
        if redact_identity:
            official_author_id = self.created_by_id if self.created_by.is_official else None
            official_participates = official_author_id is not None and any(
                (item.get('author') or {}).get('user_id') == official_author_id for item in items
            )
            author_ids = []
            for item in items:
                author_id = (item.get('author') or {}).get('user_id')
                if official_participates and author_id == official_author_id:
                    continue
                if author_id not in author_ids:
                    author_ids.append(author_id)
            pseudonyms = {author_id: -(index + 1) for index, author_id in enumerate(author_ids)}
            for item in items:
                author_id = (item.get('author') or {}).get('user_id')
                if official_participates and author_id == official_author_id:
                    continue
                pseudonym = pseudonyms[author_id]
                item['author'] = {
                    'user_id': pseudonym,
                    'name': f'{abs(pseudonym):02d}',
                    'official': False,
                    'anonymous': True,
                    'avatar_type': 'preset',
                    'avatar_uri': '',
                    'is_permanent_vip': False,
                    'chat_bubble_style': 'default',
                    'avatar_frame_style': 'none',
                }
            first_person_user_id = official_author_id if official_participates else None
        authors = []
        for item in items:
            name = str((item.get('author') or {}).get('name') or '').strip()
            if name and name not in authors:
                authors.append(name)
        return dict(
            kind='forward_bundle',
            bundle_id=self.id,
            delivery_message_id=delivery.pk if delivery else None,
            first_person_user_id=first_person_user_id,
            redacted_identity=bool(redact_identity),
            title=_('Chat history'),
            summary=', '.join(authors[:3]),
            item_count=len(items),
            items=items,
        )


class ForwardBundleItem(models.Model):
    bundle = models.ForeignKey(ForwardBundle, on_delete=models.CASCADE, related_name='items')
    position = models.PositiveIntegerField(default=0)
    original_message = models.ForeignKey(
        Message, on_delete=models.SET_NULL, null=True, blank=True, related_name='forward_snapshots',
    )
    media_resource = models.ForeignKey(
        MediaResource, on_delete=models.PROTECT, null=True, blank=True, related_name='forward_items',
    )
    message_type = models.IntegerField()
    author = models.JSONField(default=dict)
    content = models.CharField(max_length=512, blank=True, default='')
    payload = models.JSONField(default=dict)
    sent_at = models.DateTimeField()

    class Meta:
        ordering = ['position']
        constraints = [
            models.UniqueConstraint(fields=['bundle', 'position'], name='forward_bundle_unique_position'),
        ]

    def jsonl(self, request=None):
        payload = dict(self.payload or {})
        if self.message_type in (15, 16, 17, 18):
            from Message.shared_references import payload as reference_payload
            payload = reference_payload(self.message_type, payload, Message._viewer_from_request(request))
        if self.media_resource_id:
            asset = self.media_resource.asset
            path = reverse('message blob', kwargs={'blob_slug': asset.blob_slug})
            path = asset.delivery_path(path)
            payload['uri'] = request.build_absolute_uri(path) if request is not None else path
            if self.message_type in (MessageTypeChoice.IMAGE, MessageTypeChoice.VIDEO):
                thumbnail_path = reverse('message blob thumbnail', kwargs={'blob_slug': asset.blob_slug})
                thumbnail_path = asset.delivery_path(thumbnail_path, thumbnail=True)
                payload['thumbnail_uri'] = request.build_absolute_uri(thumbnail_path) if request is not None else thumbnail_path
            if self.message_type == MessageTypeChoice.IMAGE:
                payload['image_metadata'] = asset.jsonl()
            elif self.message_type == MessageTypeChoice.VIDEO:
                payload['video_metadata'] = asset.jsonl()
            elif self.message_type == MessageTypeChoice.FILE:
                payload['file_name'] = self.media_resource.file_name or payload.get('file_name') or '文件'
        return dict(
            position=self.position,
            type=self.message_type,
            author=self.author,
            content=self.content,
            payload=payload,
            sent_at=self.sent_at.timestamp(),
        )
