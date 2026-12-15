"""Durable descriptions, short-lived playback URLs and a single shared parse job."""
from urllib.parse import parse_qs, urlparse


def signed_expiry(url):
    """Only use explicit CDN deadlines. Opaque tokens and the note's age say nothing."""
    if not isinstance(url, str):
        return None
    try:
        params = parse_qs(urlparse(url).query)
    except ValueError:
        return None
    deadlines = []
    for key, values in params.items():
        key = key.lower()
        if key not in {'expires', 'expire', 'x-expires', 'deadline', 'wstime', 'auth_key'}:
            continue
        value = values[0].split('-', 1)[0]
        try:
            seconds = int(value, 16 if key == 'wstime' else 10)
        except ValueError:
            continue
        if seconds >= 10**12:
            seconds //= 1000
        if 0 < seconds < 10**11:
            deadlines.append(seconds)
    return min(deadlines, default=None)


def social_status(preview, *, cached, now):
    data = preview.provider_data or {}
    provider = data.get('provider', '')
    gallery = provider.endswith('_gallery')
    urls = (data.get('images') or []) if gallery else [data.get('video_url')]
    expires = min((ts for url in urls if (ts := signed_expiry(url))), default=None)
    active = bool(preview.error.startswith(preview.SOCIAL_PARSE_MARKER) and preview.updated_at
                  and preview.updated_at > now - preview.SOCIAL_PARSE_TTL)
    missing = not urls or not all(urls)
    stale = missing or bool(expires and expires <= now.timestamp()) or bool(preview.error)
    if active:
        state = 'refreshing' if cached else 'parsing'
    elif not cached:
        state = 'unparsed'
    else:
        state = 'expired' if stale else 'ready'
    error = getattr(preview, '_social_error', '')
    if not active and not error and (preview.error or (cached and missing) or (not cached and preview.fetched_at)):
        error = 'unavailable'
    return dict(parse_state=state, parse_revision=preview.parse_revision, media_expires_at=expires,
                parsing=active, requires_parse=state in ('unparsed', 'expired'),
                parse_error='' if active else error)
