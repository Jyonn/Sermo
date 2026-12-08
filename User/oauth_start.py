import re
from urllib.parse import urlencode, urlsplit

from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.translation import get_language_from_request
from django.views.decorators.http import require_safe

from PlatformAdmin.frontend_releases import SITES
from User.oauth import OAuthError
from User.oauth_application_views import authorization_details


SITE_ORIGINS = {key: origin for origin, key in SITES.items()}
SITE_COOKIE = '__Host-frienden-oauth-site'
LOGIN_HINT = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}:([1-9][0-9]{0,15})')
MAX_SAFE_USER_ID = 2**53 - 1

COPY = {
    'zh-CN': {
        'heading': '选择登录站点',
        'application': '请求登录的应用',
        'hint': '选择你常用的站点，可继续使用在该站点登录的账号。',
        'automatic': '自动选择站点',
        'manual': '手动选择',
        'recommended': '推荐',
        'invalid': '登录请求无效或已过期，请返回应用重新发起。',
        'missing': '请从要登录的应用点击「以 Frienden 登录」。',
    },
    'en': {
        'heading': 'Choose a sign-in site',
        'application': 'Requesting application',
        'hint': 'Choose your usual site to continue with an account already signed in there.',
        'automatic': 'Choose automatically',
        'manual': 'Choose a site',
        'recommended': 'Recommended',
        'invalid': 'This sign-in request is invalid or expired. Start again from the application.',
        'missing': 'Select “Sign in with Frienden” in the application you want to use.',
    },
}


def recommended_site(request, callback, site_hint=None):
    remembered = request.COOKIES.get(SITE_COOKIE)
    if remembered in SITE_ORIGINS:
        return remembered
    if site_hint in SITE_ORIGINS:
        return site_hint

    for url in (request.headers.get('Referer', ''), callback):
        try:
            host = urlsplit(url).hostname or ''
        except ValueError:
            continue
        if host.endswith('.6-79.cn'):
            return 'friendenMirror'
        if host.endswith('.jyonn.space'):
            break
    return 'friendenPrimary'


def protected_response(response):
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    response['X-Frame-Options'] = 'DENY'
    response['Content-Security-Policy'] = (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    )
    return response


def consent_url(site, parameters):
    return f'{SITE_ORIGINS[site]}/oauth/authorize?{urlencode(parameters)}'


@require_safe
def oauth_start(request):
    language = 'zh-CN' if get_language_from_request(request).startswith('zh') else 'en'
    copy = COPY[language]
    context = {'copy': copy, 'language': language}

    def page(status=200, **options):
        return protected_response(render(request, 'user/oauth_start.html', {**context, **options}, status=status))

    if not request.GET:
        return page(error=copy['missing'])

    query = request.GET.copy()
    mode_values = query.pop('mode', ['choose'])
    site_values = query.pop('site', [])
    site_hints = query.pop('site_hint', [])
    try:
        if (len(mode_values) != 1 or mode_values[0] not in ('choose', 'auto')
                or site_values and (len(site_values) != 1 or site_values[0] not in SITE_ORIGINS or mode_values[0] == 'auto')
                or site_hints and (len(site_hints) != 1 or site_hints[0] not in SITE_ORIGINS)):
            raise OAuthError('invalid_request', 'Invalid site selection')
        params, _, flow, app = authorization_details(query)
        forwarded = {'request_id': query['request_id']} if flow else params.copy()
        if not flow and 'login_hint' in query:
            hints = query.getlist('login_hint')
            match = LOGIN_HINT.fullmatch(hints[0]) if len(hints) == 1 else None
            if not match or int(match[1]) > MAX_SAFE_USER_ID:
                raise OAuthError('invalid_request', 'Invalid account hint')
            forwarded['login_hint'] = hints[0]
    except OAuthError:
        return page(status=400, error=copy['invalid'])

    recommended = recommended_site(request, params['redirect_uri'], next(iter(site_hints), None))
    if site_values or mode_values[0] == 'auto':
        selected = site_values[0] if site_values else recommended
        response = HttpResponseRedirect(consent_url(selected, forwarded))
        if site_values:
            response.set_cookie(SITE_COOKIE, selected, max_age=90 * 86400, secure=True, httponly=True, samesite='Lax')
        return protected_response(response)

    path = reverse('oauth start')
    return page(
        application=app.name,
        automatic=consent_url(recommended, forwarded),
        preferred_host=urlsplit(SITE_ORIGINS[recommended]).hostname,
        sites=[
            {
                'name': 'Frienden 友间' if key.startswith('frienden') else 'Sermo 言浪',
                'host': urlsplit(origin).hostname,
                'href': f'{path}?{urlencode({**forwarded, "site": key})}',
                'recommended': key == recommended,
            }
            for key, origin in SITE_ORIGINS.items()
        ],
    )
