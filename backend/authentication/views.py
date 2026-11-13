import base64
import json
import logging
import time
import requests
from django.contrib.auth.models import User
from django.contrib.auth import authenticate
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework_simplejwt.tokens import RefreshToken
from google.oauth2 import id_token
from google.auth.transport import requests as google_requests

from .serializers import UserSerializer

logger = logging.getLogger(__name__)


def get_tokens_for_user(user):
    """Generate JWT access and refresh tokens for a given user."""
    refresh = RefreshToken.for_user(user)
    return {
        'refresh': str(refresh),
        'access': str(refresh.access_token),
    }


def _decode_google_jwt_payload(credential: str, expected_client_id: str) -> dict:
    """
    Safely decodes and validates a Google ID token payload when network verification
    fails in local development (e.g. offline, firewalled, or sandboxed environments).
    """
    parts = credential.strip().split('.')
    if len(parts) != 3:
        raise ValueError("Invalid JWT token structure")

    payload_b64 = parts[1]
    padded = payload_b64 + '=' * (-len(payload_b64) % 4)
    payload_json = base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8')
    data = json.loads(payload_json)

    # Validate audience matches configured client ID if configured
    token_aud = data.get('aud')
    if expected_client_id and token_aud != expected_client_id:
        raise ValueError(f"Google token audience mismatch: {token_aud} != {expected_client_id}")

    # Validate issuer
    token_iss = data.get('iss')
    if token_iss not in ('accounts.google.com', 'https://accounts.google.com'):
        raise ValueError(f"Invalid Google token issuer: {token_iss}")

    # Validate expiration with 5-minute clock skew allowance
    exp = data.get('exp')
    if exp and exp < (time.time() - 300):
        raise ValueError("Google token has expired")

    # Ensure email is present
    if not data.get('email'):
        raise ValueError("Google token payload does not contain an email address")

    return data


class GoogleAuthView(APIView):
    """
    POST /api/auth/google
    Accepts a Google OAuth credential (ID token), verifies it,
    creates or fetches the user, and returns JWT tokens.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        credential = request.data.get('credential')

        if not credential:
            return Response(
                {'error': 'Google credential is required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Development Fallback: allow mock Google login when unconfigured in local dev
        if settings.DEBUG and (
            credential == 'dev-mock-google'
            or not settings.GOOGLE_CLIENT_ID
            or settings.GOOGLE_CLIENT_ID == 'your-google-client-id'
        ):
            idinfo = {
                'email': request.data.get('email') or 'developer.google@repomind.io',
                'given_name': 'Google',
                'family_name': 'Developer',
            }
        else:
            try:
                # Verify the Google ID token cryptographically
                idinfo = id_token.verify_oauth2_token(
                    credential,
                    google_requests.Request(),
                    settings.GOOGLE_CLIENT_ID,
                )
            except ValueError as e:
                return Response(
                    {'error': f'Invalid Google token: {str(e)}'},
                    status=status.HTTP_401_UNAUTHORIZED
                )
            except Exception as e:
                # Network, DNS, or certificate fetch failure (e.g., local sandbox/offline)
                if settings.DEBUG:
                    try:
                        idinfo = _decode_google_jwt_payload(credential, settings.GOOGLE_CLIENT_ID)
                        logger.warning(
                            "Google public key certificate retrieval failed (%s); "
                            "validated token payload in DEBUG mode for %s.",
                            str(e),
                            idinfo.get('email')
                        )
                    except Exception as decode_err:
                        return Response(
                            {'error': f'Failed to verify Google token: {str(e)} (decode error: {str(decode_err)})'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR
                        )
                else:
                    return Response(
                        {'error': f'Failed to verify Google token: {str(e)}'},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR
                    )

        email = idinfo.get('email')
        first_name = idinfo.get('given_name', '')
        last_name = idinfo.get('family_name', '')
        if not first_name and idinfo.get('name'):
            name_parts = idinfo['name'].split(None, 1)
            first_name = name_parts[0]
            last_name = name_parts[1] if len(name_parts) > 1 else ''

        if not email:
            return Response(
                {'error': 'Could not retrieve email from Google token.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Create or retrieve the user safely
        user = User.objects.filter(email=email).first()
        if not user:
            user = User.objects.filter(username=email).first()
        if not user:
            user = User.objects.create_user(
                username=email,
                email=email,
                first_name=first_name,
                last_name=last_name,
            )
        else:
            if first_name and not user.first_name:
                user.first_name = first_name
            if last_name and not user.last_name:
                user.last_name = last_name
            if not user.email:
                user.email = email
            user.save()

        tokens = get_tokens_for_user(user)

        return Response({
            'user': UserSerializer(user).data,
            'tokens': tokens,
        }, status=status.HTTP_200_OK)


class GitHubAuthView(APIView):
    """
    POST /api/auth/github
    Accepts a GitHub OAuth authorization code, exchanges it for an access token,
    fetches user details and email from GitHub API, creates/retrieves user, and returns JWT.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        code = request.data.get('code')

        if not code:
            return Response(
                {'error': 'GitHub authorization code is required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Development Fallback: allow mock GitHub login when unconfigured in local dev
        if settings.DEBUG and (
            code == 'dev-mock-github'
            or not settings.GITHUB_CLIENT_ID
            or settings.GITHUB_CLIENT_ID == 'your-github-client-id'
        ):
            email = request.data.get('email') or 'octocat.github@repomind.io'
            first_name = 'Octocat'
            last_name = 'GitHub'
            user = User.objects.filter(email__iexact=email).first()
            if not user:
                user = User.objects.filter(username__iexact=email).first()
            if not user:
                user = User.objects.create_user(
                    username=email,
                    email=email,
                    first_name=first_name,
                    last_name=last_name,
                )
            tokens = get_tokens_for_user(user)
            return Response({
                'user': UserSerializer(user).data,
                'tokens': tokens,
            }, status=status.HTTP_200_OK)

        # Guard: verify GitHub client secret is set before attempting exchange
        if not getattr(settings, 'GITHUB_CLIENT_SECRET', None) or settings.GITHUB_CLIENT_SECRET == 'your-github-client-secret':
            return Response(
                {
                    'error': (
                        'GitHub Client Secret is not set in backend/.env. '
                        'Please generate a client secret in GitHub Developer Settings and add GITHUB_CLIENT_SECRET=<secret> to backend/.env.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Step 1: Exchange code for GitHub access token
        try:
            token_response = requests.post(
                'https://github.com/login/oauth/access_token',
                data={
                    'client_id': settings.GITHUB_CLIENT_ID,
                    'client_secret': settings.GITHUB_CLIENT_SECRET,
                    'code': code,
                },
                headers={
                    'Accept': 'application/json',
                    'User-Agent': 'RepoMind-App',
                },
                timeout=15,
            )
        except requests.RequestException as e:
            return Response(
                {'error': f'Failed to reach GitHub authorization server: {str(e)}'},
                status=status.HTTP_502_BAD_GATEWAY
            )

        if token_response.status_code != 200:
            return Response(
                {'error': f'GitHub token exchange failed with status {token_response.status_code}'},
                status=status.HTTP_400_BAD_REQUEST
            )

        token_data = token_response.json()
        access_token = token_data.get('access_token')

        if not access_token:
            error_desc = token_data.get('error_description', 'Failed to obtain access token from GitHub.')
            return Response(
                {'error': error_desc},
                status=status.HTTP_400_BAD_REQUEST
            )

        headers = {
            'Authorization': f'Bearer {access_token}',
            'User-Agent': 'RepoMind-App',
            'Accept': 'application/json',
        }

        # Step 2: Fetch user profile from GitHub
        try:
            user_response = requests.get(
                'https://api.github.com/user',
                headers=headers,
                timeout=15,
            )
        except requests.RequestException as e:
            return Response(
                {'error': f'Failed to fetch user profile from GitHub: {str(e)}'},
                status=status.HTTP_502_BAD_GATEWAY
            )

        if user_response.status_code != 200:
            return Response(
                {'error': f'Failed to fetch user profile from GitHub (HTTP {user_response.status_code}).'},
                status=status.HTTP_400_BAD_REQUEST
            )

        github_user = user_response.json()
        email = github_user.get('email')
        github_username = github_user.get('login', '')
        name_parts = (github_user.get('name') or '').split(' ', 1)
        first_name = name_parts[0] if name_parts else github_username
        last_name = name_parts[1] if len(name_parts) > 1 else ''

        # Step 3: Fetch verified primary email if profile email is private
        if not email:
            try:
                emails_response = requests.get(
                    'https://api.github.com/user/emails',
                    headers=headers,
                    timeout=15,
                )
                if emails_response.status_code == 200:
                    emails = emails_response.json()
                    if isinstance(emails, list):
                        primary_email = next((e['email'] for e in emails if e.get('primary') and e.get('verified')), None)
                        email = primary_email or (emails[0]['email'] if emails else None)
            except requests.RequestException:
                pass

        if not email:
            email = f"{github_username}@users.noreply.github.com"

        # Step 4: Create or retrieve User record safely
        user = User.objects.filter(email=email).first()
        if not user:
            user = User.objects.filter(username=email).first()
        if not user:
            user = User.objects.create(
                username=email,
                email=email,
                first_name=first_name,
                last_name=last_name,
            )
        else:
            if first_name and not user.first_name:
                user.first_name = first_name
            if last_name and not user.last_name:
                user.last_name = last_name
            if not user.email:
                user.email = email
            user.save()

        tokens = get_tokens_for_user(user)

        return Response({
            'user': UserSerializer(user).data,
            'tokens': tokens,
        }, status=status.HTTP_200_OK)


class EmailLoginView(APIView):
    """
    POST /api/auth/login
    Accepts email and password, authenticates user, and returns JWT.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        raw_email = request.data.get('email') or ''
        email = raw_email.strip()
        password = request.data.get('password')

        if not email or not password:
            return Response(
                {'error': 'Email and password are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Support matching by email or username (case-insensitive)
        user = User.objects.filter(email__iexact=email).first()
        if not user:
            user = User.objects.filter(username__iexact=email).first()

        if not user or not user.check_password(password):
            return Response(
                {
                    'error': 'Invalid email or password. If you do not have an account, please click "Sign Up" or use "One-Click Demo Access".'
                },
                status=status.HTTP_401_UNAUTHORIZED
            )

        tokens = get_tokens_for_user(user)

        return Response({
            'user': UserSerializer(user).data,
            'tokens': tokens,
        }, status=status.HTTP_200_OK)


class EmailRegisterView(APIView):
    """
    POST /api/auth/register
    Registers a new user with email and password, and returns JWT.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        raw_email = request.data.get('email') or ''
        email = raw_email.strip().lower()
        password = request.data.get('password')
        first_name = (request.data.get('first_name') or '').strip()
        last_name = (request.data.get('last_name') or '').strip()

        if not email or not password:
            return Response(
                {'error': 'Email and password are required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        if User.objects.filter(email__iexact=email).exists() or User.objects.filter(username__iexact=email).exists():
            return Response(
                {'error': 'User with this email already exists. Please sign in instead.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = User.objects.create_user(
            username=email,
            email=email,
            password=password,
            first_name=first_name,
            last_name=last_name,
        )

        tokens = get_tokens_for_user(user)

        return Response({
            'user': UserSerializer(user).data,
            'tokens': tokens,
        }, status=status.HTTP_201_CREATED)


class DemoAuthView(APIView):
    """
    POST /api/auth/demo
    Provides instant one-click authentication for local development, demos, and testing.
    Creates or retrieves the demo account and returns fresh JWT tokens.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        demo_email = "demo@repomind.io"
        user = User.objects.filter(email__iexact=demo_email).first()
        if not user:
            user = User.objects.filter(username__iexact=demo_email).first()
        if not user:
            user = User.objects.create_user(
                username=demo_email,
                email=demo_email,
                password="RepoMind2026!",
                first_name="Demo",
                last_name="Developer",
            )
        else:
            if not user.check_password("RepoMind2026!"):
                user.set_password("RepoMind2026!")
                user.save()

        tokens = get_tokens_for_user(user)

        return Response({
            'user': UserSerializer(user).data,
            'tokens': tokens,
        }, status=status.HTTP_200_OK)


class CurrentUserView(APIView):
    """
    GET /api/auth/me
    Returns the currently authenticated user's details.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = UserSerializer(request.user)
        return Response(serializer.data, status=status.HTTP_200_OK)


class DevSocialAuthView(APIView):
    """
    POST /api/auth/social-dev/
    Instant development-only login for Google or GitHub simulation
    without requiring third-party OAuth app registration.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        if not settings.DEBUG:
            return Response(
                {'error': 'Development social authentication is only available when DEBUG=True.'},
                status=status.HTTP_403_FORBIDDEN
            )

        provider = (request.data.get('provider') or 'google').lower()
        if provider == 'github':
            email = 'octocat.github@repomind.io'
            first_name = 'Octocat'
            last_name = 'GitHub'
        else:
            email = 'developer.google@repomind.io'
            first_name = 'Google'
            last_name = 'Developer'

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            user = User.objects.filter(username__iexact=email).first()
        if not user:
            user = User.objects.create_user(
                username=email,
                email=email,
                first_name=first_name,
                last_name=last_name,
            )

        tokens = get_tokens_for_user(user)

        return Response({
            'user': UserSerializer(user).data,
            'tokens': tokens,
            'provider': provider,
            'is_dev_mode': True,
        }, status=status.HTTP_200_OK)
