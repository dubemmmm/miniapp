"""Sign-in, registration and the signed-in user's own account.

The website keeps using session cookies. The app signs in here and gets a
short-lived access token plus a long-lived refresh token (rotated on every
use), which it sends as `Authorization: Bearer <access>`.
"""
from allauth.account.forms import ResetPasswordForm
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.signals import user_logged_in
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken

from properties.forms import ExternalUserRegistrationForm
from properties.models import ClientInvitation, UserProfile

from .serializers import MeSerializer, ProfileUpdateSerializer


def session_payload(request, user):
    """Fresh tokens plus the user, as returned by login and register."""
    refresh = RefreshToken.for_user(user)
    return {
        'access': str(refresh.access_token),
        'refresh': str(refresh),
        'user': MeSerializer(user, context={'request': request}).data,
    }


def _authenticate(request, identifier, password):
    """Sign in with a username or an email address. Accounts on the site are
    keyed by username and emails are not unique, so an email is tried against
    each account that carries it."""
    user = authenticate(request._request, username=identifier, password=password)
    if user is None and '@' in identifier:
        for username in User.objects.filter(email__iexact=identifier).values_list('username', flat=True)[:5]:
            user = authenticate(request._request, username=username, password=password)
            if user is not None:
                break
    return user


class LoginView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'auth'

    def post(self, request):
        identifier = str(request.data.get('username') or request.data.get('email') or '').strip()
        password = request.data.get('password') or ''
        if not identifier or not password:
            return Response({'detail': 'Enter your username or email and your password.'},
                            status=status.HTTP_400_BAD_REQUEST)

        user = _authenticate(request, identifier, password)
        if user is None:
            return Response({'detail': 'Incorrect username, email or password.'},
                            status=status.HTTP_401_UNAUTHORIZED)

        # Same hook the website's login fires: records last_login and, for
        # clients, the "Signed in" entry on the staff activity page.
        user_logged_in.send(sender=user.__class__, request=request._request, user=user)
        return Response(session_payload(request, user))


class LogoutView(APIView):
    """Revoke a refresh token so it can no longer mint access tokens."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        token = request.data.get('refresh')
        if token:
            try:
                RefreshToken(token).blacklist()
            except TokenError:
                pass  # already expired or revoked: nothing left to do
        return Response(status=status.HTTP_204_NO_CONTENT)


class InvitationCheckView(APIView):
    """Lets the sign-up screen confirm a code before asking for the rest."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'auth'

    def post(self, request):
        code = str(request.data.get('code') or '').strip()
        invitation = ClientInvitation.objects.filter(code=code).first() if code else None
        return Response({'valid': bool(invitation and invitation.is_valid())})


class RegisterView(APIView):
    """Client sign-up. Invitation-only, like the website: validation is the
    website's own registration form, so the rules cannot drift."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'register'

    def post(self, request):
        data = {key: request.data.get(key, '') for key in (
            'username', 'first_name', 'last_name', 'email', 'phone', 'invitation_code')}
        data = {key: str(value).strip() for key, value in data.items()}
        password = request.data.get('password') or ''
        data['password1'] = data['password2'] = password
        # The app asks for an email, not a username.
        data['username'] = data['username'] or data['email']

        form = ExternalUserRegistrationForm(data)
        errors = {}
        if not form.is_valid():
            errors = {field: [str(e) for e in errs] for field, errs in form.errors.items()}
            if 'password2' in errors or 'password1' in errors:
                errors['password'] = errors.pop('password2', []) + errors.pop('password1', [])
        if data['email'] and User.objects.filter(email__iexact=data['email']).exists():
            errors.setdefault('email', []).append('An account with this email address already exists.')
        if errors:
            return Response({'errors': errors}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            user = form.save()
            form.invitation.mark_as_used(user)
        return Response(session_payload(request, user), status=status.HTTP_201_CREATED)


class MeView(APIView):
    def get(self, request):
        return Response(MeSerializer(request.user, context={'request': request}).data)

    def patch(self, request):
        serializer = ProfileUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = request.user

        staff_fields = [field for field in ('whatsapp_number', 'bio') if field in data]
        profile = getattr(user, 'profile', None)
        if staff_fields and not (profile and profile.is_employee):
            return Response({'errors': {field: ['Only staff have this setting.'] for field in staff_fields}},
                            status=status.HTTP_400_BAD_REQUEST)

        changed = [field for field in ('first_name', 'last_name') if field in data]
        for field in changed:
            setattr(user, field, data[field])
        if changed:
            user.save(update_fields=changed)

        profile_fields = [field for field in ('phone', 'whatsapp_number', 'bio') if field in data]
        if profile_fields:
            # Reuse the instance already cached on the user, so the response reflects the save.
            if profile is None:
                profile = UserProfile.objects.create(user=user)
                user.profile = profile
            for field in profile_fields:
                setattr(profile, field, data[field])
            profile.save(update_fields=profile_fields)
        return Response(MeSerializer(user, context={'request': request}).data)


class PasswordResetView(APIView):
    """Forgot password: email a reset link. This is the website's own reset
    form, so the email and the page it links to are the same ones. The answer
    is identical whether or not the address has an account."""
    permission_classes = [AllowAny]
    throttle_scope = 'auth'

    def post(self, request):
        form = ResetPasswordForm({'email': (request.data.get('email') or '').strip()})
        if not form.is_valid():
            return Response({'errors': {'email': form.errors.get('email', ['Enter a valid email address.'])}},
                            status=status.HTTP_400_BAD_REQUEST)
        form.save(request._request)
        return Response({'detail': 'If that address has an account, a reset link is on its way.'})


class PasswordChangeView(APIView):
    """Changing the password signs every other device out; this one gets new tokens."""
    throttle_scope = 'auth'

    def post(self, request):
        user = request.user
        current = request.data.get('current_password') or ''
        new = request.data.get('new_password') or ''
        if not user.check_password(current):
            return Response({'errors': {'current_password': ['Your current password is incorrect.']}},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            validate_password(new, user)
        except DjangoValidationError as exc:
            return Response({'errors': {'new_password': list(exc.messages)}},
                            status=status.HTTP_400_BAD_REQUEST)
        user.set_password(new)
        user.save(update_fields=['password'])
        return Response(session_payload(request, user))
