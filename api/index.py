"""Strava -> GitHub Actions sync.

Receives Strava webhook events, fetches the new activity from the Strava API
and forwards a compact version of it to GitHub via `repository_dispatch`.

Endpoints:
  GET/POST /strava_webhook   Strava webhook (validation + events)
  GET      /health           Status of Redis, Strava tokens and subscription
  GET      /auth?key=...     Start Strava OAuth to (re)connect the account
  GET      /auth/callback    OAuth redirect target, stores new tokens
  GET      /subscribe?key=.. Create the Strava webhook subscription
"""

import hmac
import json
import os
import time
from urllib.parse import urlencode

import polyline
import redis
import requests
from flask import Flask, jsonify, redirect, request

app = Flask(__name__)

REDIS_URL = os.environ.get('REDIS_URL')
STRAVA_CLIENT_ID = os.environ.get('STRAVA_CLIENT_ID')
STRAVA_CLIENT_SECRET = os.environ.get('STRAVA_CLIENT_SECRET')
STRAVA_VERIFY_TOKEN = os.environ.get('STRAVA_VERIFY_TOKEN')
# Optional: only accept events / OAuth logins for this athlete.
STRAVA_ATHLETE_ID = os.environ.get('STRAVA_ATHLETE_ID')
# Secret for /auth and /subscribe. Falls back to STRAVA_VERIFY_TOKEN.
ADMIN_KEY = os.environ.get('ADMIN_KEY') or STRAVA_VERIFY_TOKEN
GITHUB_TOKEN = os.environ.get('GITHUB_TOKEN')
GITHUB_REPO_OWNER = os.environ.get('GITHUB_REPO_OWNER')
GITHUB_REPO_NAME = os.environ.get('GITHUB_REPO_NAME')
GITHUB_EVENT_TYPE = os.environ.get('GITHUB_EVENT_TYPE')

STRAVA_API = 'https://www.strava.com/api/v3'
STRAVA_TOKEN_URL = 'https://www.strava.com/oauth/token'
TOKENS_KEY = 'strava_tokens'
HTTP_TIMEOUT = 10

_redis_client = None


class AuthError(Exception):
    """Strava tokens are missing or invalid; re-authorization via /auth is needed."""


def get_redis():
    global _redis_client
    if _redis_client is None:
        if not REDIS_URL:
            raise RuntimeError('REDIS_URL is not set')
        _redis_client = redis.Redis.from_url(REDIS_URL, socket_timeout=5, socket_connect_timeout=5)
    return _redis_client


def get_tokens():
    """Return stored tokens, falling back to the initial env tokens."""
    try:
        raw = get_redis().get(TOKENS_KEY)
        if raw:
            return json.loads(raw)
    except Exception as e:
        print(f"Error reading tokens from Redis: {e}")

    return {
        'access_token': os.environ.get('STRAVA_INITIAL_ACCESS_TOKEN'),
        'refresh_token': os.environ.get('STRAVA_INITIAL_REFRESH_TOKEN'),
    }


def save_tokens(tokens):
    try:
        get_redis().set(TOKENS_KEY, json.dumps(tokens))
    except Exception as e:
        print(f"Error saving tokens to Redis: {e}")


def _store_token_response(token_json, previous=None):
    tokens = dict(previous or {})
    for key in ('access_token', 'refresh_token', 'expires_at'):
        if token_json.get(key) is not None:
            tokens[key] = token_json[key]
    athlete = token_json.get('athlete') or {}
    if athlete.get('id'):
        tokens['athlete_id'] = athlete['id']
    save_tokens(tokens)
    return tokens


def refresh_tokens(tokens):
    refresh_token = tokens.get('refresh_token')
    if not refresh_token:
        raise AuthError('No refresh token available')
    resp = requests.post(STRAVA_TOKEN_URL, data={
        'client_id': STRAVA_CLIENT_ID,
        'client_secret': STRAVA_CLIENT_SECRET,
        'refresh_token': refresh_token,
        'grant_type': 'refresh_token',
    }, timeout=HTTP_TIMEOUT)
    if resp.status_code in (400, 401):
        raise AuthError(f'Token refresh rejected by Strava: {resp.status_code} {resp.text}')
    resp.raise_for_status()
    print('Strava access token refreshed.')
    return _store_token_response(resp.json(), tokens)


def valid_tokens():
    tokens = get_tokens()
    expires_at = tokens.get('expires_at')
    if not tokens.get('access_token') or (expires_at and expires_at < time.time() + 60):
        tokens = refresh_tokens(tokens)
    return tokens


def strava_get(path):
    """GET from the Strava API, refreshing the token once on 401."""
    tokens = valid_tokens()
    for attempt in range(2):
        resp = requests.get(f'{STRAVA_API}{path}',
                            headers={'Authorization': f"Bearer {tokens['access_token']}"},
                            timeout=HTTP_TIMEOUT)
        if resp.status_code == 401 and attempt == 0:
            print('Strava returned 401, refreshing token and retrying.')
            tokens = refresh_tokens(tokens)
            continue
        if resp.status_code == 401:
            raise AuthError('Strava rejected the access token after refresh')
        resp.raise_for_status()
        return resp.json()


def decode_route(activity):
    summary = (activity.get('map') or {}).get('summary_polyline')
    if not summary:
        return []
    try:
        return polyline.decode(summary)
    except Exception as e:
        print(f"Could not decode polyline: {e}")
        return []


def dispatch_to_github(activity_id, owner_id, activity):
    data = {
        'event_type': GITHUB_EVENT_TYPE,
        'client_payload': {
            'activity_id': activity_id,
            'owner_id': owner_id,
            'activity_data': {
                'name': activity.get('name'),
                'distance': activity.get('distance'),
                'sport_type': activity.get('sport_type'),
                'start_date': activity.get('start_date'),
                'average_speed': activity.get('average_speed'),
                'decoded_polyline': decode_route(activity),
            },
        },
    }
    resp = requests.post(
        f'https://api.github.com/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/dispatches',
        headers={
            'Accept': 'application/vnd.github+json',
            'Authorization': f'token {GITHUB_TOKEN}',
        },
        json=data,
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()


def process_activity(activity_id, owner_id):
    activity = strava_get(f'/activities/{activity_id}')
    print(f"Fetched activity {activity_id} ({activity.get('sport_type')}).")
    owner_id = owner_id or (activity.get('athlete') or {}).get('id')
    dispatch_to_github(activity_id, owner_id, activity)
    print(f"Triggered GitHub Action for activity {activity_id}.")


def _key_ok(key):
    return bool(ADMIN_KEY) and bool(key) and hmac.compare_digest(str(key), str(ADMIN_KEY))


def _base_url():
    return request.url_root.rstrip('/').replace('http://', 'https://', 1)


@app.route('/strava_webhook', methods=['GET', 'POST'])
def strava_webhook():
    if request.method == 'GET':
        mode = request.args.get('hub.mode')
        token = request.args.get('hub.verify_token')
        challenge = request.args.get('hub.challenge')
        if mode == 'subscribe' and STRAVA_VERIFY_TOKEN and token == STRAVA_VERIFY_TOKEN:
            print('Webhook subscription validated.')
            return jsonify({'hub.challenge': challenge})
        print('Webhook verification failed.')
        return 'Forbidden', 403

    payload = request.get_json(silent=True) or {}
    print('Received Strava webhook:', payload)

    if payload.get('aspect_type') == 'create' and payload.get('object_type') == 'activity':
        owner_id = payload.get('owner_id')
        if STRAVA_ATHLETE_ID and str(owner_id) != str(STRAVA_ATHLETE_ID):
            print(f'Ignoring event for unexpected athlete {owner_id}.')
        else:
            try:
                process_activity(payload.get('object_id'), owner_id)
            except AuthError as e:
                print(f'AUTH ERROR: {e}. Re-authorize via /auth?key=...')
            except Exception as e:
                print(f'Failed to process activity {payload.get("object_id")}: {e!r}')

    # Always acknowledge so Strava does not retry or drop the subscription.
    return jsonify({'status': 'success'}), 200


@app.route('/health')
def health():
    status = {'redis': 'unknown', 'tokens': 'unknown', 'subscription': 'unknown'}

    try:
        get_redis().ping()
        status['redis'] = 'ok'
    except Exception as e:
        status['redis'] = f'error: {e.__class__.__name__}'

    try:
        athlete = strava_get('/athlete')  # real API call, refreshes on 401
        status['tokens'] = 'ok'
        status['athlete_id'] = athlete.get('id')
        status['token_expires_at'] = get_tokens().get('expires_at')
    except AuthError as e:
        status['tokens'] = f'needs re-authorization: {e}'
    except Exception as e:
        status['tokens'] = f'error: {e.__class__.__name__}'

    try:
        resp = requests.get(f'{STRAVA_API}/push_subscriptions', params={
            'client_id': STRAVA_CLIENT_ID,
            'client_secret': STRAVA_CLIENT_SECRET,
        }, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        subs = resp.json()
        status['subscription'] = 'ok' if subs else 'missing'
        status['subscription_callbacks'] = [s.get('callback_url') for s in subs]
    except Exception as e:
        status['subscription'] = f'error: {e.__class__.__name__}'

    healthy = status['redis'] == 'ok' and status['tokens'] == 'ok' and status['subscription'] == 'ok'
    return jsonify(status), 200 if healthy else 503


@app.route('/auth')
def auth_start():
    key = request.args.get('key')
    if not _key_ok(key):
        return 'Forbidden', 403
    params = {
        'client_id': STRAVA_CLIENT_ID,
        'response_type': 'code',
        'redirect_uri': f'{_base_url()}/auth/callback',
        'approval_prompt': 'auto',
        'scope': 'read,activity:read_all',
        'state': key,
    }
    return redirect(f'https://www.strava.com/oauth/authorize?{urlencode(params)}')


@app.route('/auth/callback')
def auth_callback():
    if not _key_ok(request.args.get('state')):
        return 'Forbidden', 403
    if request.args.get('error'):
        return f"Authorization failed: {request.args.get('error')}", 400
    code = request.args.get('code')
    if not code:
        return 'Missing code', 400

    resp = requests.post(STRAVA_TOKEN_URL, data={
        'client_id': STRAVA_CLIENT_ID,
        'client_secret': STRAVA_CLIENT_SECRET,
        'code': code,
        'grant_type': 'authorization_code',
    }, timeout=HTTP_TIMEOUT)
    if not resp.ok:
        return f'Token exchange failed: {resp.status_code}', 502
    token_json = resp.json()

    athlete_id = (token_json.get('athlete') or {}).get('id')
    if STRAVA_ATHLETE_ID and str(athlete_id) != str(STRAVA_ATHLETE_ID):
        return 'This Strava account is not allowed.', 403

    _store_token_response(token_json)
    try:
        get_redis().ping()
    except Exception:
        return 'Got new tokens, but Redis is not reachable, so they could not be saved. Check REDIS_URL.', 500
    return 'Strava connected. New tokens saved. Check /health.', 200


@app.route('/sync')
def sync_one():
    """Manually (re)send one activity to GitHub, e.g. to backfill missed ones."""
    if not _key_ok(request.args.get('key')):
        return 'Forbidden', 403
    activity_id = request.args.get('id', '')
    if not activity_id.isdigit():
        return 'Missing or invalid id', 400
    try:
        process_activity(int(activity_id), STRAVA_ATHLETE_ID)
    except AuthError as e:
        return jsonify({'status': 'auth_error', 'error': str(e)}), 401
    except Exception as e:
        return jsonify({'status': 'error', 'error': repr(e)}), 502
    return jsonify({'status': 'dispatched', 'activity_id': int(activity_id)}), 200


@app.route('/subscribe')
def subscribe():
    if not _key_ok(request.args.get('key')):
        return 'Forbidden', 403
    resp = requests.post(f'{STRAVA_API}/push_subscriptions', data={
        'client_id': STRAVA_CLIENT_ID,
        'client_secret': STRAVA_CLIENT_SECRET,
        'callback_url': f'{_base_url()}/strava_webhook',
        'verify_token': STRAVA_VERIFY_TOKEN,
    }, timeout=HTTP_TIMEOUT)
    return jsonify({'status_code': resp.status_code, 'response': resp.json() if resp.content else None}), \
        200 if resp.ok else 502


# Local development: python api/index.py
if __name__ == '__main__':
    app.run(port=5000, debug=True)
