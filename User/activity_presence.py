"""Opt-out, friend-only activities. Never embed these in cached public profiles."""
import json
import re
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views import View

from Activity.room_lifecycle import playing_games
from Friendship.models import Friendship
from Message.providers.pocklo import share_token
from User.models import ListeningPresence, User
from User.presence import effective_presence_mode, public_presence
from utils import auth


SONG_PAGES = {
    'netease_music': 'https://music.163.com/#/song?id={}',
    'qq_music': 'https://y.qq.com/n/ryqq/songDetail/{}',
    'qishui_music': 'https://music.douyin.com/qishui/share/track?track_id={}',
    'kuwo_music': 'https://www.kuwo.cn/play_detail/{}',
}


# Public Frienden releases only. Never forward a listener's temporary audio URL.
LETTER_TRACK = 'https://api.sermo.jyonn.space/resources/assets/813/display/d97b591163bbafdea2993e0ee3f1d952f462f5340d3ac055642ef9833890366f'
LETTER_ID = 'letter-2026-v5'

COVER_HOSTS = {
    'netease_music': r'p\d+\.music\.126\.net',
    'qq_music': r'y\.gtimg\.cn',
    'kugou_music': r'img\w*\.kugou\.com',
    'kuwo_music': r'[\w.-]+\.kuwo\.cn',
    'apple_music': r'is\d+[-\w]*\.mzstatic\.com',
    'qishui_music': r'[\w.-]+\.(?:douyinpic|byteimg)\.com',
}


def track_summary(track):
    # Never relay client-supplied URLs, lyrics, signed covers or library credentials.
    if not isinstance(track, dict):
        raise ValueError()
    provider = track.get('provider')
    song = str(track.get('song_id', ''))
    title = track.get('title')
    artists = track.get('artists', [])
    if (not isinstance(provider, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,96}', song)
            or not isinstance(title, str) or not title.strip() or not isinstance(artists, list)
            or any(not isinstance(name, str) for name in artists)):
        raise ValueError()
    if provider == 'frienden_music' and song == LETTER_ID:
        return dict(provider=provider, song_id=LETTER_ID, title='又一年，友间', artists=['Frienden'],
                    url=LETTER_TRACK, audio_url=LETTER_TRACK)
    if provider in SONG_PAGES:
        url = SONG_PAGES[provider].format(song)
    elif provider == 'pocklo_music' and (token := share_token(track.get('canonical_url'))):
        url = f'https://pocklo.jyonn.space/share/{token}'
    elif provider == 'apple_music' and song.isdecimal():
        source = track.get('canonical_url')
        path = urlsplit(source).path if isinstance(source, str) else ''
        region = path.split('/')[1] if re.match(r'^/[a-z]{2}/', path) else 'cn'
        url = f'https://music.apple.com/{region}/song/{song}'
    elif provider == 'kugou_music' and re.fullmatch('[a-fA-F0-9]{32}', song):
        url = f'https://www.kugou.com/song/#hash={song}'
    else:
        raise ValueError()
    summary = dict(provider=provider, title=title.strip()[:255], artists=[a[:100] for a in artists[:8]], url=url)
    if provider == 'pocklo_music':
        # Resolve artwork with the recipient's public share session.
        if re.fullmatch(r'[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}', song):
            summary['song_id'] = song
    else:
        cover = track.get('cover_url')
        if (isinstance(cover, str) and len(cover) <= 1024 and
                # NetEase uses padded Base64 path segments ending in '=' or '=='.
                re.fullmatch(r'https://' + COVER_HOSTS[provider] + r'/[a-zA-Z0-9._/~%+=-]+', cover)):
            summary['cover_url'] = cover
    return summary


class ListeningView(View):
    @auth.require_user
    def post(self, request):
        try:
            if len(request.body) > 8192:
                raise ValueError()
            body = json.loads(request.body)
            if not isinstance(body, dict) or not isinstance(body.get('playback_id'), str):
                raise ValueError()
            playback = UUID(body['playback_id'])
            track = None if body.get('track') is None else track_summary(body['track'])
        except (ValueError, TypeError):
            return JsonResponse({'identifier': 'PRESENCE@INVALID_TRACK'}, status=400)

        if track is None:
            # A paused player must not clear playback on another device.
            ListeningPresence.objects.filter(user=request.user, playback_id=playback).delete()
            return {}
        now = timezone.now()
        ListeningPresence.objects.filter(expires_at__lte=now).delete()
        with transaction.atomic():
            user = User.objects.select_for_update().only('interface_preferences').get(pk=request.user.pk)
            prefs = user.interface_preferences or {}
            if prefs.get('show_music_status', True) and effective_presence_mode(prefs, now) != 'invisible':
                ListeningPresence.objects.update_or_create(user=user, defaults=dict(
                    playback_id=playback, track=track, expires_at=now + timedelta(seconds=50)))
        return {}


def friend_activities(viewer, user_ids, now):
    """One visibility policy for the private chat list and individual profiles."""
    if not user_ids:
        return {}
    peers = set(user_ids) - {viewer.pk}
    relations = Friendship.accepted_relations_of(viewer).filter(
        Q(user_low_id__in=peers) | Q(user_high_id__in=peers))
    allowed = {viewer.pk}
    for low, high in relations.values_list('user_low_id', 'user_high_id'):
        allowed.add(high if low == viewer.pk else low)
    users = User.objects.filter(pk__in=allowed.intersection(user_ids), space_id=viewer.space_id,
                                is_deleted=False, last_heartbeat__gt=User.online_heartbeat_cutoff(now))
    games, music = [], []
    for user in users.only('last_heartbeat', 'interface_preferences'):
        if not public_presence(user, now)['is_alive']:
            continue
        prefs = user.interface_preferences or {}
        if prefs.get('show_game_status', True):
            games.append(user.pk)
        if prefs.get('show_music_status', True):
            music.append(user.pk)
    result = {}
    if games:
        result = {uid: {'game': game} for uid, game in playing_games(games, now).items()}
    tracks = ListeningPresence.objects.filter(user_id__in=music, expires_at__gt=now)
    for uid, track in tracks.values_list('user_id', 'track'):
        result.setdefault(uid, {})['music'] = track
    return result


class FriendActivitiesView(View):
    @auth.require_user
    def get(self, request, user_id):
        return friend_activities(request.user, {user_id}, timezone.now()).get(user_id, {})
