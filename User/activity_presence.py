"""Opt-out, friend-only activities. Never embed these in cached public profiles."""
import json
import re
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views import View

from Activity.room_lifecycle import playing_game
from Friendship.models import Friendship, FriendshipStatusChoice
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


def track_summary(track):
    # Never relay playback URLs, lyrics, signed covers or library credentials.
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
    return dict(provider=provider, title=title.strip()[:255], artists=[a[:100] for a in artists[:8]], url=url)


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


class FriendActivitiesView(View):
    @auth.require_user
    def get(self, request, user_id):
        viewer = request.user
        user = User.objects.filter(pk=user_id, space_id=viewer.space_id, is_deleted=False).first()
        if not user:
            return {}
        if user.pk != viewer.pk:
            relation = Friendship.between(user, viewer)
            if not relation or relation.status != FriendshipStatusChoice.ACCEPTED:
                return {}
        now = timezone.now()
        if not public_presence(user, now)['is_alive']:
            return {}
        prefs = user.interface_preferences or {}
        result = {}
        if prefs.get('show_game_status', True) and (game := playing_game(user.pk, now)):
            result['game'] = game
        if prefs.get('show_music_status', True):
            track = ListeningPresence.objects.filter(user=user, expires_at__gt=now).values_list('track', flat=True).first()
            if track:
                result['music'] = track
        return result
