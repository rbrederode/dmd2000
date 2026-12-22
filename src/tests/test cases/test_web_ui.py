"""The production WEB process owns distinct public API and private UI listeners."""
import os
import json
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time

import pytest
import requests
from flask import Flask
from web.security import init_security, save_user, db


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize('stop_signal, local_launch', [
    (signal.SIGINT, False), (signal.SIGTERM, True)])
def test_combined_web_private_ui_and_public_api_shutdown(tmp_path, stop_signal, local_launch):
    api_port, ui_port, cmd_port, tm_port = [free_port() for _ in range(4)]
    state = tmp_path / 'auth'
    logs = tmp_path / 'diagnostic-logs'
    (logs / 'app').mkdir(parents=True)
    (logs / 'trace').mkdir()
    (logs / 'app/tm.log').write_text('live test application log\n')
    (logs / 'trace/tm.html').write_text('<html><head></head><body><details>live test trace</details></body></html>')
    (tmp_path / 'LaunchConfig.json').write_text(json.dumps({
        '_type': 'LaunchConfigModel', 'profile': 'test', 'log_dir': str(logs), 'launches': []}))
    config_source = Path(__file__).resolve().parents[2] / 'config/rotation/DishList.json'
    (tmp_path / 'DishList.json').write_bytes(config_source.read_bytes())
    auth_app = Flask('bootstrap')
    security = init_security(auth_app, state)
    with auth_app.app_context():
        save_user(security.datastore, {'username': 'admin', 'password': 'test-password-123', 'role': 'admin'})
        db.session.remove()
        db.engine.dispose()
    src = Path(__file__).resolve().parents[2]
    env = {**os.environ, 'PYTHONPATH': str(src), 'WEBHOOK_SECRET': 'test-web-secret'}
    env['DMD_UI_PUBLIC_ORIGIN'] = '' if local_launch else 'https://console.example'
    if local_launch:
        config = json.loads((src / 'config/local/LaunchConfig.json').read_text())
        env.pop('WEBHOOK_SECRET')
        env.update(next(item['env'] for item in config['launches'] if item['entity_id'] == 'web001'))
        env['DMD_UI_STATE_DIR'] = str(state)
    env['WEB_COMMAND_ENDPOINTS'] = json.dumps({'web': {'host': '127.0.0.1', 'port': cmd_port}})
    log = tmp_path / 'combined.log'
    api = f'http://127.0.0.1:{api_port}'
    ui = f'http://127.0.0.1:{ui_port}'
    with log.open('w') as output:
        process = subprocess.Popen([sys.executable, '-m', 'web.web_server', '--profile_dir', str(tmp_path),
            '--http_port', str(api_port), '--ui_port', str(ui_port), '--cmd_port', str(cmd_port),
            '--tm_port', str(tm_port), '--ui_state_dir', str(state), '--ui_data_root', str(tmp_path),
            '--ost_database', str(tmp_path / 'ost.sqlite'), '--ost_environment', 'integration-test',
            '--ui_cache_dir', str(tmp_path / 'cache'), '--headless'],
            cwd=src, env=env, stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                assert process.poll() is None, log.read_text()
                try:
                    if requests.get(ui + '/login', timeout=.3).status_code == 200:
                        break
                except requests.RequestException:
                    time.sleep(.05)
            else:
                pytest.fail(log.read_text())
            assert requests.get(api + '/health', timeout=2).status_code == 200
            if not local_launch:
                public_page = requests.get(ui + '/login', headers={'Host': 'console.example'}, timeout=2)
                assert public_page.status_code == 200
                assert '; Secure' in public_page.headers['Set-Cookie']
            if local_launch:
                key = state / 'local-webhook.key'
                assert key.stat().st_mode & 0o777 == 0o600
                assert key.read_text() and key.read_text() not in log.read_text()
            assert requests.get(ui + '/', allow_redirects=False, timeout=2).status_code == 302
            assert requests.get(ui + '/api/auth/me', timeout=2).status_code == 401
            assert requests.get(ui + '/api/diagnostics/tm/log', timeout=2).status_code == 401
            session = requests.Session()
            page = session.get(ui + '/login', timeout=2)
            token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page.text).group(1)
            result = session.post(ui + '/login', data={'username': 'admin', 'password': 'test-password-123', 'csrf_token': token}, timeout=3)
            assert result.status_code == 200 and 'auth.js' in result.text
            identity = session.get(ui + '/api/auth/me', timeout=2).json()
            assert identity['can_manage_users']
            # Observation planning also reads saved profiles without a running TM.
            options = session.get(ui + '/api/design/options', timeout=5)
            assert options.status_code == 200, options.text
            assert options.json()['payload']['tm_connected'] is False
            definition = json.loads((src / 'config/rotation/obs_solar_drive_1min.json').read_text())
            csrf_headers = {'X-CSRFToken':identity['csrf_token']}
            imported = session.post(ui + '/api/design/import', json={'definition':definition}, headers=csrf_headers, timeout=5)
            assert imported.status_code == 200, imported.text
            design = imported.json()['payload']['observations'][0]
            preview = session.post(ui + '/api/design/preview', json=design, headers=csrf_headers, timeout=5)
            assert preview.status_code == 200, preview.text
            assert preview.json()['payload']['obs_list'][0]['dsh_id'] == design['dsh_id']
            rejected = session.post(ui + '/api/design/submit', json=design, headers=csrf_headers, timeout=5)
            assert rejected.status_code == 503 and rejected.json()['code'] == 'not_connected'
            # OST works through the real private console/API listeners with no TM.
            from datetime import datetime, timedelta
            settings = session.get(ui + '/api/web/ost/settings', timeout=3).json()['payload']
            assert settings['environment'] == 'integration-test' and settings['execution_enabled']
            start = datetime.fromisoformat(settings['bookable_start']) + timedelta(hours=1)
            estimate = session.post(ui + '/api/web/ost/estimate', headers=csrf_headers, timeout=5,
                json=dict(dsh_id=design['dsh_id'], observation=definition, start=start.isoformat(),
                          end=(start+timedelta(hours=1)).isoformat()))
            assert estimate.status_code == 200, estimate.text
            timing = estimate.json()['payload']
            assert timing['total'] + timing['margin'] == 3600
            booking = {'dsh_id':settings['dishes'][0]['dsh_id'], 'title':'Independent OST booking',
                       'start':start.isoformat(), 'end':(start+timedelta(hours=1)).isoformat()}
            created = session.post(ui + '/api/web/ost/bookings', json=booking,
                headers={'X-CSRFToken':identity['csrf_token']}, timeout=3)
            assert created.status_code == 201, created.text
            saved = created.json()['payload']['booking']
            assert saved['owner'] == 'admin'
            calendar = session.get(ui + '/api/web/ost/calendar', params={
                'start':start.isoformat(), 'end':(start+timedelta(hours=2)).isoformat(),
                'dsh_id':booking['dsh_id']}, timeout=3).json()['payload']
            assert calendar['slots'][0]['available'] is False
            assert calendar['reservations'][0]['id'] == saved['id']
            cancelled = session.post(ui + '/api/web/ost/bookings/' + saved['id'] + '/cancel',
                json={'revision':saved['revision']}, headers={'X-CSRFToken':identity['csrf_token']}, timeout=3)
            assert cancelled.status_code == 200 and cancelled.json()['payload']['booking']['status'] == 'CANCELLED'
            command = session.post(ui + '/api/commands', headers={'X-CSRFToken': identity['csrf_token']},
                json={'app': 'web', 'cmd': 'trace', 'value': 'ON'}, timeout=8)
            assert command.status_code == 200 and command.json()['status'] == 'success', command.text
            assert session.get(ui + '/api/diagnostics/web/trace', timeout=2).status_code == 200
            assert session.get(ui + '/api/web/profiles', timeout=3).status_code == 200
            assert session.get(ui + '/api/opt/config', timeout=2).status_code == 200
            diagnostic = session.get(ui + '/api/diagnostics/tm/log', timeout=2)
            assert diagnostic.status_code == 200 and diagnostic.json()['payload']['content'] == 'live test application log\n'
            trace = session.get(ui + '/api/diagnostics/tm/trace', timeout=2)
            assert trace.status_code == 200 and 'live test trace' in trace.json()['payload']['content']
            download = session.get(ui + '/api/diagnostics/tm/log?download=1', timeout=2)
            assert download.content == (logs / 'app/tm.log').read_bytes()
            # Port-sharing cookies must never grant access to the public token API.
            assert session.get(api + '/api/profiles', timeout=2).status_code == 401
            for path in ('/', '/login', '/api/opt/config', '/api/admin/users', '/auth.js', '/api/diagnostics/tm/log', '/api/commands'):
                assert session.get(api + path, timeout=2).status_code == 404
            assert requests.get(ui + '/login', headers={'Host': 'public.example'}, timeout=2).status_code == 403
            assert session.post(ui + '/api/admin/users', json={'username': 'other', 'password': 'other-password-123'}, timeout=2).status_code == 400
            response = session.post(ui + '/api/admin/users', headers={'X-CSRFToken': identity['csrf_token']}, json={
                'username': 'other', 'password': 'other-password-123', 'role': 'viewer'}, timeout=3)
            assert response.status_code == 201
            process.send_signal(stop_signal)
            process.wait(timeout=10)
            assert process.returncode == 0, log.read_text()
            assert 'Exception in thread' not in log.read_text(), log.read_text()
            assert 'Bad file descriptor' not in log.read_text(), log.read_text()
            assert 'Error stopping WEB listener' not in log.read_text(), log.read_text()
            for port in (api_port, ui_port):
                with socket.socket() as sock:
                    assert sock.connect_ex(('127.0.0.1', port)) != 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
