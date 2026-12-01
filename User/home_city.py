import gzip
import json
import math
import time
import unicodedata
from functools import lru_cache
from pathlib import Path

import requests
from django.conf import settings
from django.core.cache import cache


WEATHER_STYLES = frozenset({'weather-ink', 'weather-print', 'weather-paper', 'weather-pixel'})
WEATHER_TTL = 900
ATLAS = Path(__file__).with_name('data') / 'home_city_atlas.json.gz'


def _normalize(value):
    return ''.join(c for c in unicodedata.normalize('NFKD', value.casefold()) if c.isalnum())


@lru_cache(maxsize=1)
def atlas():
    with gzip.open(ATLAS, 'rt', encoding='utf-8') as source:
        return json.load(source)


def place_payload(place_id, language):
    row = atlas().get(place_id)
    if not row:
        return None
    country_code, country, region, region_zh, city, city_zh = row[:6]
    chinese = str(language).startswith('zh')
    label = region_zh if chinese else region
    result = {'id': place_id, 'country_code': country_code, 'country': country, 'region': label}
    if city:
        result['city'] = (city_zh or city) if chinese else city
    return result


@lru_cache(maxsize=1)
def _search_index():
    result = {}
    for place_id, row in atlas().items():
        iso, country, region, region_zh, city, city_zh = row[:6]
        primary = {iso, region, region_zh, city, city_zh, region + city, region_zh + city_zh}
        if iso == 'CN':
            primary.update({region_zh.removesuffix('省') + city_zh, region_zh + city_zh.removesuffix('市')})
        else:
            primary.update({region + country, region + iso})
        result[place_id] = ({_normalize(name) for name in primary if name}, set(row[8]))
    return result


def search_places(query, language):
    needle = _normalize(query)
    if len(needle) < 2:
        return []
    ranked = []
    for place_id, (primary, aliases) in _search_index().items():
        if needle in primary:
            score = 0
        elif needle in aliases:
            score = 1
        elif any(part.startswith(needle) for part in primary):
            score = 2
        elif any(needle in alias for alias in aliases | primary):
            score = 3
        else:
            continue
        ranked.append((score, place_id))
    return [place_payload(place_id, language) for _, place_id in sorted(ranked)[:16]]


def _ring_contains(ring, x, y):
    previous_x, previous_y = ring[-2:]
    contained = False
    for index in range(0, len(ring), 2):
        current_x, current_y = ring[index:index + 2]
        if ((current_y > y) != (previous_y > y)
                and x < (previous_x - current_x) * (y - current_y) / (previous_y - current_y) + current_x):
            contained = not contained
        previous_x, previous_y = current_x, current_y
    return contained


def locate_place(latitude, longitude, language):
    x, y = longitude * 10000, latitude * 10000
    for place_id, row in atlas().items():
        for bounds, rings in row[9]:
            left, bottom, right, top = bounds
            if (left <= x <= right and bottom <= y <= top and _ring_contains(rings[0], x, y)
                    and not any(_ring_contains(ring, x, y) for ring in rings[1:])):
                return place_payload(place_id, language)
    # Simplified coastal and historic boundaries can leave gaps. Suggest a
    # nearby city center only when there is a single plausible local match.
    nearby = []
    longitude_scale = math.cos(math.radians(latitude))
    for place_id, row in atlas().items():
        if row[0] != 'CN':
            continue
        distance = 111 * math.hypot(latitude - row[6], (longitude - row[7]) * longitude_scale)
        if distance < 8:
            nearby.append((distance, place_id))
    if len(nearby) == 1:
        return place_payload(nearby[0][1], language)
    return None


def weather_kind(code):
    if code == 0:
        return 'clear'
    if code in (1, 2, 3):
        return 'cloudy'
    if code in (45, 48):
        return 'fog'
    if code in (71, 73, 75, 77, 85, 86):
        return 'snow'
    if code in (95, 96, 99):
        return 'storm'
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        return 'rain'
    return None


def city_weather(place_id, *, refresh=False):
    if not place_id:
        return None
    key = f'home-city-weather:v1:{place_id}'
    cached = cache.get(key)
    if cached is not None or not refresh:
        return cached or None
    row = atlas().get(place_id)
    if not row or not cache.add(f'{key}:request', True, timeout=25):
        return None
    endpoint = getattr(settings, 'CITY_WEATHER_FORECAST_URL', 'https://api.open-meteo.com/v1/forecast')
    api_key = getattr(settings, 'CITY_WEATHER_FORECAST_KEY', '')
    parameters = {'latitude': row[6], 'longitude': row[7], 'current': 'weather_code,is_day'}
    if api_key:
        parameters['apikey'] = api_key
    try:
        response = requests.get(endpoint, params=parameters, timeout=5)
        response.raise_for_status()
        current = response.json()['current']
        kind = weather_kind(current['weather_code'])
        if kind is None or current['is_day'] not in (0, 1):
            raise ValueError('Unexpected weather response')
        result = {'kind': kind, 'daylight': current['is_day'] == 1, 'expires_at': int(time.time()) + WEATHER_TTL}
    except (requests.RequestException, ValueError, KeyError, TypeError):
        cache.set(key, {}, timeout=120)
        return None
    cache.set(key, result, timeout=WEATHER_TTL)
    return result


def public_avatar_weather(user):
    return city_weather(user.home_city_id) if user.avatar_frame_style in WEATHER_STYLES else None
