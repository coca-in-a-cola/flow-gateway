"""Read-only operator console. Never instantiate the mutable ledger store."""
from __future__ import annotations

import html
import json
from contextlib import closing
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .client_registry import ClientRegistry

ROOT = Path('/var/lib/flow-gateway-python')
REGISTRY = Path(os.environ.get('FLOW_CONSOLE_REGISTRY', ROOT / 'clients.json'))
LEDGER = Path(os.environ.get('FLOW_CONSOLE_LEDGER', ROOT / 'idempotency.db'))


def service_status():
    try:
        result = subprocess.run(['systemctl', 'show', 'flow-gateway-python.service', '--property=ActiveState', '--property=WorkingDirectory'], capture_output=True, text=True, timeout=2, check=True)
        properties = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        state = properties.get('ActiveState', '')
        match = re.search(r'/releases/([0-9a-f]{40})(?:/|$)', properties.get('WorkingDirectory', ''))
        if state not in {'active', 'inactive', 'activating', 'deactivating', 'failed', 'reloading'} or not match:
            raise ValueError('incomplete service information')
        return {'state': state, 'revision': match.group(1)}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'state': 'unavailable', 'revision': None}


def status_snapshot(registry=REGISTRY, ledger=LEDGER):
    now = time.time()
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    month = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    service = service_status()
    data = {'degraded': [], 'service': service, 'ledger': {'counts': None, 'today': None, 'month': None}, 'clients': [], 'recent_attempts': []}
    if service['state'] == 'unavailable':
        data['degraded'].append('Service state unavailable')
    try:
        # Atomic registry replacement means an unlocked read sees one complete version.
        if not Path(registry).is_file():
            raise ValueError('missing registry')
        records = ClientRegistry(registry)._read()
        for client_id, record in sorted(records.items()):
            prefix = record.get('prefix')
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', client_id) or not isinstance(prefix, str) or not re.fullmatch(r'fgc_[A-Za-z0-9_-]{8}', prefix):
                raise ValueError('invalid registry metadata')
            tools = record['allowed_tools']
            if any(not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', t) for t in tools):
                raise ValueError('invalid tool metadata')
            data['clients'].append({k: record[k] for k in ('id', 'prefix', 'enabled', 'revoked', 'allowed_tools', 'day_limit', 'month_limit')} | {'day_usage': None, 'month_usage': None})
    except (OSError, ValueError, TypeError, UnicodeError):
        data['clients'] = []
        data['degraded'].append('Client registry unavailable or corrupt')
    try:
        uri = Path(ledger).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            counts = dict(db.execute('SELECT status, COUNT(*) FROM idempotency_records GROUP BY status'))
            totals = db.execute('SELECT COUNT(*) FILTER (WHERE created_at >= ?), COUNT(*) FILTER (WHERE created_at >= ?) FROM idempotency_records', (today, month)).fetchone()
            usage = {row[0]: row[1:] for row in db.execute('SELECT client_id, COUNT(*) FILTER (WHERE claimed_at > ?), COUNT(*) FILTER (WHERE claimed_at > ?) FROM budget_usage GROUP BY client_id', (now - 86400, now - 30 * 86400))}
            rows = db.execute('SELECT created_at, updated_at, status, result_json FROM idempotency_records ORDER BY created_at DESC LIMIT 20').fetchall()
        attempts = []
        for created, updated, outcome, raw in rows:
            if outcome not in ('SUCCEEDED', 'FAILED', 'UNKNOWN', 'PENDING'):
                raise ValueError('invalid status')
            result = json.loads(raw) if raw else {}
            if not isinstance(result, dict):
                raise ValueError('invalid result')
            size = result.get('evidence_bytes')
            additional = result.get('additional_candidates')
            attempts.append({'timestamp': datetime.fromtimestamp(created, timezone.utc).isoformat(), 'outcome': outcome, 'elapsed_seconds': round(max(0, updated - created), 1) if outcome != 'PENDING' else None, 'attribution_path': None, 'candidates': additional + 1 if type(additional) is int and 0 <= additional < 1000 else None, 'byte_size': size if type(size) is int and 0 <= size < 2**40 else None})
        data['ledger'] = {'counts': {key: counts.get(key, 0) for key in ('SUCCEEDED', 'FAILED', 'UNKNOWN', 'PENDING')}, 'today': totals[0], 'month': totals[1]}
        data['recent_attempts'] = attempts
        for client in data['clients']:
            client['day_usage'], client['month_usage'] = usage.get(client['id'], (0, 0))
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        data['degraded'].append('Ledger unavailable or corrupt')
    return data


def render(data):
    def esc(value):
        return html.escape(str(value) if value is not None else '—')
    service = data['service']
    warning = '<div class="notice" role="status">Degraded · ' + ' · '.join(map(esc, data['degraded'])) + '</div>' if data['degraded'] else '<div class="notice good">Sources available</div>'
    counts = data['ledger']['counts'] or {}
    metrics = ''.join(f'<article><span>{esc(label)}</span><strong>{esc(value)}</strong></article>' for label, value in [('Succeeded', counts.get('SUCCEEDED')), ('Failed', counts.get('FAILED')), ('Unknown', counts.get('UNKNOWN')), ('Today · UTC', data['ledger']['today']), ('This month · UTC', data['ledger']['month'])])
    clients = ''.join('<tr>' + ''.join(f'<td data-label="{esc(label)}">{esc(value)}</td>' for label, value in [('Client', c['id']), ('Token prefix', c['prefix']), ('State', 'Revoked' if c['revoked'] else ('Enabled' if c['enabled'] else 'Disabled')), ('Allowed tools', ', '.join(c['allowed_tools'])), ('24h usage / limit', f"{c['day_usage'] if c['day_usage'] is not None else '—'} / {c['day_limit']}"), ('30d usage / limit', f"{c['month_usage'] if c['month_usage'] is not None else '—'} / {c['month_limit']}")]) + '</tr>' for c in data['clients'])
    attempts = ''.join('<tr>' + ''.join(f'<td data-label="{esc(label)}">{esc(value)}</td>' for label, value in [('Time · UTC', a['timestamp']), ('Outcome', a['outcome']), ('Elapsed · s', a['elapsed_seconds']), ('Attribution', a['attribution_path']), ('Candidates', a['candidates']), ('Bytes', a['byte_size'])]) + '</tr>' for a in data['recent_attempts'])
    def table(headers, rows):
        return '<div class="table"><table><thead><tr>' + ''.join(f'<th scope="col">{esc(h)}</th>' for h in headers) + '</tr></thead><tbody>' + (rows or f'<tr><td colspan="{len(headers)}">No records available</td></tr>') + '</tbody></table></div>'
    return '''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Flow Gateway · Operator</title><style>
:root{color-scheme:dark;--bg:#10151d;--panel:#19222d;--ink:#edf2f6;--muted:#a9bac8;--line:#364858;--accent:#8bd5ba;--warn:#ffd28a}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:1rem/1.5 system-ui,sans-serif}main{max-width:90rem;margin:auto;padding:2rem 1rem 4rem}header{display:flex;flex-wrap:wrap;justify-content:space-between;gap:1rem;align-items:end}h1,h2,p{margin:0}h1{font-size:clamp(1.75rem,1.4rem + 1vw,2.5rem);line-height:1.2}h2{font-size:1.2rem}small,.sub,th{color:var(--muted)}.eyebrow{color:var(--accent);font-weight:700;letter-spacing:.08em;text-transform:uppercase;font-size:.75rem}.revision{overflow-wrap:anywhere;text-align:right}.notice{margin-block:1.5rem;padding:.75rem 1rem;border:1px solid var(--warn);border-radius:.5rem;color:var(--warn)}.good{border-color:var(--accent);color:var(--accent)}.metrics{display:flex;flex-wrap:wrap;gap:.75rem}.metrics article{flex:1 1 9rem;background:var(--panel);border:1px solid var(--line);border-radius:.5rem;padding:1rem}.metrics span{display:block;color:var(--muted);font-size:.875rem}.metrics strong{font-size:1.75rem}section{margin-block-start:2rem}section .sub{margin-block:.25rem 1rem}.table{overflow-x:auto;border:1px solid var(--line);border-radius:.5rem}table{width:100%;border-collapse:collapse;text-align:left;background:var(--panel)}th,td{padding:.75rem;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}th{font-size:.75rem;text-transform:uppercase;letter-spacing:.04em}tr:last-child td{border-bottom:0}@media(max-width:48rem){.revision{text-align:left}thead{display:none}table,tbody,tr,td{display:block}tr{padding:.5rem;border-bottom:1px solid var(--line)}td{display:flex;justify-content:space-between;gap:1rem;border:0;padding:.3rem .5rem;text-align:right}td::before{content:attr(data-label);color:var(--muted);text-align:left}}
</style></head><body><main><header><div><p class="eyebrow">Operations / read only</p><h1>Flow Gateway</h1><p class="sub">Operator console</p></div><div class="revision"><small>Gateway · ''' + esc(service['state']) + '''</small><br><small>Revision ''' + esc(service['revision']) + '''</small></div></header>''' + warning + '''<section><h2>Ledger overview</h2><p class="sub">Calendar totals in UTC; records may expire after retention.</p><div class="metrics">''' + metrics + '''</div></section><section><h2>Clients</h2><p class="sub">Budget usage follows rolling 24-hour and 30-day windows.</p>''' + table(['Client', 'Token prefix', 'State', 'Allowed tools', '24h usage / limit', '30d usage / limit'], clients) + '''</section><section><h2>Recent attempts</h2><p class="sub">Latest ledger records. Attribution is unavailable where not recorded.</p>''' + table(['Time · UTC', 'Outcome', 'Elapsed · s', 'Attribution', 'Candidates', 'Bytes'], attempts) + '''</section></main></body></html>'''


async def home(request):
    return HTMLResponse(render(status_snapshot()), headers={'Cache-Control': 'no-store'})


async def health(request):
    return JSONResponse({'status': 'ok'})


async def api(request):
    return JSONResponse(status_snapshot(), headers={'Cache-Control': 'no-store'})


app = Starlette(routes=[Route('/', home), Route('/healthz', health), Route('/api/status.json', api)])

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=6081)
