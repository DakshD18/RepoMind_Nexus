import base64
import json
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.contrib.auth.models import User
from rest_framework.test import APIClient
from rest_framework import status


@override_settings(DEBUG=True)
class AuthenticationEndpointsTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.test_user = User.objects.create_user(
            username='existing@repomind.io',
            email='existing@repomind.io',
            password='TestPassword123!',
            first_name='Existing',
            last_name='Tester',
        )

    def test_demo_login_endpoint(self):
        response = self.client.post('/api/auth/demo/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn('tokens', data)
        self.assertIn('access', data['tokens'])
        self.assertIn('refresh', data['tokens'])
        self.assertEqual(data['user']['email'], 'demo@repomind.io')

    def test_social_dev_google_endpoint(self):
        response = self.client.post('/api/auth/social-dev/', {'provider': 'google'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn('tokens', data)
        self.assertEqual(data['user']['email'], 'developer.google@repomind.io')

    def test_social_dev_github_endpoint(self):
        response = self.client.post('/api/auth/social-dev/', {'provider': 'github'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn('tokens', data)
        self.assertEqual(data['user']['email'], 'octocat.github@repomind.io')

    def test_email_login_success(self):
        response = self.client.post(
            '/api/auth/login/',
            {'email': 'existing@repomind.io', 'password': 'TestPassword123!'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn('tokens', data)
        self.assertEqual(data['user']['email'], 'existing@repomind.io')

    def test_email_login_case_insensitive(self):
        response = self.client.post(
            '/api/auth/login/',
            {'email': 'EXISTING@repomind.io', 'password': 'TestPassword123!'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_email_register_and_authenticate(self):
        response = self.client.post(
            '/api/auth/register/',
            {
                'email': 'newdev@repomind.io',
                'password': 'SecurePassword2026!',
                'first_name': 'New',
                'last_name': 'Developer',
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertIn('tokens', data)
        self.assertEqual(data['user']['email'], 'newdev@repomind.io')

    def test_google_dev_mock_bypass(self):
        response = self.client.post(
            '/api/auth/google/',
            {'credential': 'dev-mock-google'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn('tokens', data)

    @override_settings(
        DEBUG=True,
        GOOGLE_CLIENT_ID='103625856195-v0rp74e177aks3k6nt298tubh25ojeui.apps.googleusercontent.com'
    )
    def test_google_network_failure_payload_fallback(self):
        # Emulate a real Google ID token received by browser
        payload = {
            'aud': '103625856195-v0rp74e177aks3k6nt298tubh25ojeui.apps.googleusercontent.com',
            'iss': 'https://accounts.google.com',
            'email': 'daksh.google@example.com',
            'name': 'Daksh Dhok',
            'exp': 9999999999,
        }
        b64_payload = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=')
        real_looking_token = f"eyJhbGciOiJSUzI1NiJ9.{b64_payload}.fake_signature"

        with patch('google.oauth2.id_token.verify_oauth2_token') as mock_verify:
            mock_verify.side_effect = Exception("Failed to resolve 'www.googleapis.com'")
            response = self.client.post(
                '/api/auth/google/',
                {'credential': real_looking_token},
                format='json',
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn('tokens', data)
        self.assertEqual(data['user']['email'], 'daksh.google@example.com')
        self.assertEqual(data['user']['first_name'], 'Daksh')
        self.assertEqual(data['user']['last_name'], 'Dhok')

    def test_github_dev_mock_bypass(self):
        response = self.client.post(
            '/api/auth/github/',
            {'code': 'dev-mock-github'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn('tokens', data)

    def test_get_current_user_profile(self):
        login_res = self.client.post(
            '/api/auth/login/',
            {'email': 'existing@repomind.io', 'password': 'TestPassword123!'},
            format='json',
        )
        token = login_res.json()['tokens']['access']
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        me_res = self.client.get('/api/auth/me/')
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertEqual(me_res.json()['email'], 'existing@repomind.io')
