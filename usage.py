"""Usage and quota of the AI apps on this computer. Read-only: nothing here writes to another app.

Every collector returns one card and is isolated from the others; a failure only marks its own card.
"""
from datetime import datetime
from pathlib import Path
import json
import os
import time
import urllib.error
import urllib.request

import platform_support as plat

TIMEOUT = 15


def card(app, name, state='ok', plan='', note='', fetched='', meters=(), facts=(), link='', link_text=''):
    """state: ok (live), cached (read from the app's own cache), off (not available now), error, link."""
    return {'id': app, 'name': name, 'state': state, 'plan': plan, 'note': note, 'fetched': fetched,
            'meters': list(meters), 'facts': [list(f) for f in facts], 'link': link, 'link_text': link_text}


def meter(label, used, reset=None, detail=''):
    """used is a percentage 0-100, or None when it is unknown."""
    if used is not None:
        used = max(0.0, min(100.0, round(float(used), 1)))
    return {'label': label, 'used': used, 'reset': moment(reset) if reset else '', 'detail': detail}


def moment(stamp):
    """'12-01 02:17（约 5 小时后）' for a Unix time."""
    left = stamp - time.time()
    text = datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M')
    if left <= 0:
        return text + '（已过）'
    if left < 3600:
        return f'{text}（约 {max(1, round(left / 60))} 分钟后）'
    if left < 48 * 3600:
        return f'{text}（约 {round(left / 3600)} 小时后）'
    return f'{text}（约 {round(left / 86400)} 天后）'


def clock(stamp=None):
    return datetime.fromtimestamp(stamp or time.time()).strftime('%m-%d %H:%M')


def fetch(url, headers=None, body=None, opener=None, timeout=TIMEOUT):
    """GET or POST JSON. Returns (status, parsed JSON or None)."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with (opener.open if opener else urllib.request.urlopen)(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def key_path(local):
    return Path(local) / 'openrouter-key'


def load_key(local):
    try:
        return key_path(local).read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def save_key(local, key):
    """Kept on this computer only, never in the shared folder."""
    path, key = key_path(local), str(key or '').strip()
    if not key:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        handle.write(key)
    if not plat.IS_WIN:
        os.chmod(path, 0o600)


def money(value):
    return f'${float(value):,.2f}'


def openrouter(local):
    name, link = 'OpenRouter', 'https://openrouter.ai/settings/credits'
    key = load_key(local)
    if not key:
        return card('openrouter', name, 'off', note='在本页下方填入 OpenRouter 密钥后显示余额。',
                    link=link, link_text='打开余额页')
    headers = {'Authorization': 'Bearer ' + key, 'Accept': 'application/json'}
    status, info = fetch('https://openrouter.ai/api/v1/key', headers)
    if status in (401, 403):
        return card('openrouter', name, 'error', note='密钥无效或已停用。', link=link, link_text='打开余额页')
    if status != 200 or not isinstance(info, dict):
        return card('openrouter', name, 'error', note=f'接口返回异常（HTTP {status}）。', link=link, link_text='打开余额页')
    info = info.get('data') or {}
    meters, facts = [], []
    _, credits = fetch('https://openrouter.ai/api/v1/credits', headers)
    credits = (credits or {}).get('data') if isinstance(credits, dict) else None
    if credits and credits.get('total_credits') is not None:
        bought, spent = float(credits['total_credits']), float(credits.get('total_usage') or 0)
        if bought > 0:
            meters.append(meter('账户余额', spent / bought * 100, detail=f'剩余 {money(bought - spent)}，共充值 {money(bought)}'))
        else:
            facts.append(('账户余额', money(bought - spent)))
    if info.get('limit') is not None:
        limit, remaining = float(info['limit']), float(info.get('limit_remaining') or 0)
        if limit > 0:
            meters.append(meter('此密钥限额', (limit - remaining) / limit * 100,
                                detail=f'剩余 {money(remaining)}，上限 {money(limit)}'))
    for label, field in (('今日消耗', 'usage_daily'), ('本周消耗', 'usage_weekly'), ('本月消耗', 'usage_monthly'),
                         ('此密钥累计消耗', 'usage')):
        if info.get(field) is not None:
            facts.append((label, money(info[field])))
    return card('openrouter', name, 'ok', plan='免费层' if info.get('is_free_tier') else '', fetched=clock(),
                meters=meters, facts=facts, link=link, link_text='打开余额页')


# ---- apps without a readable quota ----


def collect(local):
    portals = [
        ('claude', 'Claude', 'https://claude.ai/settings/usage'),
        ('codex', 'Codex', 'https://chatgpt.com/codex/settings/usage'),
        ('devin', 'Devin', 'https://app.devin.ai'),
        ('workbuddy', 'WorkBuddy', 'https://www.codebuddy.cn/profile/plan'),
        ('gemini', 'Gemini API', 'https://aistudio.google.com/usage'),
        ('chatgpt', 'ChatGPT', 'https://chatgpt.com'),
        ('grok', 'Grok', 'https://grok.com'),
    ]
    cards = [card(app, name, 'link', link=url, link_text='打开服务页面') for app, name, url in portals]
    try:
        balance = openrouter(local)
    except (OSError, ValueError, TypeError) as exc:
        balance = card('openrouter', 'OpenRouter', 'error', note=type(exc).__name__)
    return {'time': clock(), 'cards': [balance, *cards], 'has_openrouter_key': bool(load_key(local))}
