"""Public console origin remains authenticated and accepts only same-origin writes."""
import re

import pytest

from ui.opt_service import create_app
from web.security import init_security, save_user, db


@pytest.mark.parametrize('origin', [
    'http://console.example', 'https://*.example', 'https://user@console.example',
    'https://console.example/path', 'https://console.example?query=1',
    'https://console.example#fragment', 'https://console.example:invalid',
])
def test_reject_invalid_public_origin(tmp_path, origin):
    with pytest.raises(ValueError):
        create_app([tmp_path], tmp_path / 'cache', public_origin=origin)


def test_public_console_login_csrf_and_proxy_boundary(tmp_path):
    app = create_app([tmp_path], tmp_path / 'cache', public_origin='https://console.example')
    app.testing = True
    security = init_security(app, tmp_path / 'auth')
    password = 'test-password-12345'
    with app.app_context():
        save_user(security.datastore, {'username': 'admin', 'password': password, 'role': 'admin'})
    client = app.test_client()

    def call(path, **kwargs):
        # cloudflared speaks HTTP on loopback; the configured public origin is HTTPS.
        kwargs.setdefault('environ_overrides', {'REMOTE_ADDR': '127.0.0.1'})
        return client.open(path, base_url='http://console.example', **kwargs)

    try:
        assert call('/api/auth/me').status_code == 401
        page = call('/login')
        assert page.status_code == 200
        assert all('; Secure' in cookie for cookie in page.headers.getlist('Set-Cookie'))
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page.text).group(1)
        headers = {'Origin': 'https://console.example', 'Referer': 'https://console.example/login'}
        result = call('/login', method='POST', headers=headers,
                      data={'username': 'admin', 'password': password, 'csrf_token': token})
        assert result.status_code == 302, result.text
        assert all('; Secure' in cookie for cookie in result.headers.getlist('Set-Cookie'))
        identity = call('/api/auth/me')
        assert identity.status_code == 200
        payload = {'username': 'viewer', 'password': password, 'role': 'viewer'}
        assert call('/api/admin/users', method='POST', json=payload, headers=headers).status_code == 400
        headers['X-CSRFToken'] = identity.json['csrf_token']
        assert call('/api/admin/users', method='POST', json=payload, headers={
            **headers, 'Origin': 'https://evil.example'}).status_code == 403
        assert call('/api/admin/users', method='POST', json=payload, headers=headers).status_code == 201
        assert call('/login', environ_overrides={'REMOTE_ADDR': '192.0.2.1'}).status_code == 403
        assert call('/login', headers={'Host': 'evil.example',
            'X-Forwarded-Host': 'console.example', 'X-Forwarded-Proto': 'https'}).status_code == 403
        assert client.get('/login', base_url='http://localhost').status_code == 200
    finally:
        app.extensions['opt_jobs'].close()
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


def test_default_console_still_rejects_public_host(tmp_path):
    app = create_app([tmp_path], tmp_path / 'cache', public_origin='')
    try:
        assert app.test_client().get('/login', base_url='https://console.example',
            environ_overrides={'REMOTE_ADDR': '127.0.0.1'}).status_code == 403
    finally:
        app.extensions['opt_jobs'].close()
