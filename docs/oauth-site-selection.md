# Frienden OAuth sign-in sites

Start browser authorization at `https://api.sermo.jyonn.space/oauth/start`. Use the same registered `client_id`, exact `redirect_uri`, `scope`, random `state`, `response_type=code`, `code_challenge` and `code_challenge_method=S256` already sent to the authorization page. An existing `login_hint` can also be passed.

- The default is the site picker. It offers Frienden and Sermo on both domains, and indicates the recommended site.
- Add `mode=auto` to go directly to that recommendation. The API uses the browser's last manual choice first, then an optional `site_hint`, the requesting application's domain or registered callback, and defaults to `frienden.jyonn.space`. A mirror client with a main-site callback can send `site_hint=friendenMirror`.
- For a space-bound request, pass `request_id` instead of the authorization parameters. Creating, expiring and consuming requests follows the existing authorization flow.

The selected site uses its own sign-in session and asks for consent as usual. The API hands off the original authorization parameters. Token exchange, redirect URI registration and callback validation use the same interfaces as before. Direct links to a site's existing `/oauth/authorize` remain supported.
