"""Reject malformed browser input without turning authentication into a 500."""
import unittest

from web.admin import create_app as admin_app
from web.auth import create_app as auth_app
from web.tests.test_apps import OWNER_ORIGIN, FakeControl, sign_in_owner


class HostileInputTests(unittest.TestCase):
    def test_unicode_player_csrf_fails_closed(self):
        app = auth_app({'TESTING': True, 'SECRET_KEY': 'auth-test'})
        client = app.test_client()
        client.get('/auth/login')
        self.assertEqual(client.post('/auth/login', data={'csrf_token': '☃', 'password': 'bad'}).status_code, 403)

    def test_unicode_owner_password_and_csrf_fail_closed(self):
        app = admin_app({'TESTING': True, 'SECRET_KEY': 'admin-test', 'OWNER_ORIGINS': (OWNER_ORIGIN,)})
        client = app.test_client()
        client.get('/login')
        self.assertEqual(client.post('/login', headers={'Origin': OWNER_ORIGIN},
                                     data={'csrf_token': '☃', 'password': '☃'}).status_code, 403)

    def test_unicode_owner_csrf_on_controls_fails_closed(self):
        control = FakeControl()
        app = admin_app({'TESTING': True, 'SECRET_KEY': 'admin-test', 'OWNER_ORIGINS': (OWNER_ORIGIN,),
                         'GAME_STATE': lambda: {'ActiveState': 'inactive'}, 'CONTROL': control})
        client = app.test_client()
        sign_in_owner(app, client)
        client.get('/')
        self.assertEqual(client.post('/api/start', headers={'Origin': OWNER_ORIGIN}, data={'csrf_token': '☃'}).status_code, 403)
        self.assertEqual(control.commands(), [])


if __name__ == "__main__":
    unittest.main()
