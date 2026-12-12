from django import forms
from django.db import transaction, IntegrityError
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.cache import never_cache

from smsaero import SmsAeroException
from redis.exceptions import LockError

from project.phone_auth import (
    SESSION_KEY,
    verify_code,
    new_challenge,
    CHALLENGE_PREFIX,
    start_verification,
    verification_status,
    REGISTRATION_SESSION_KEY,
    VerificationPendingError,
)
from project.phone_auth_forms import PhoneAuthLoginInput, PhoneAuthVerifyInput

from allauth.account.models import Login
from allauth.account.stages import LoginByCodeStage, LoginStageController, PhoneVerificationStage
from allauth.account.adapter import get_adapter
from allauth.core.exceptions import RateLimited
from allauth.headless.base.views import APIView
from allauth.headless.account.views import VerifyPhoneView, ConfirmLoginCodeView
from allauth.headless.base.response import RateLimitResponse, AuthenticationResponse
from allauth.account.internal.flows.login import perform_login, record_authentication
from allauth.account.internal.flows.signup import complete_signup
from allauth.headless.internal.restkit.inputs import Input
from allauth.headless.internal.restkit.response import APIResponse
from allauth.account.internal.flows.login_by_code import LoginCodeVerificationProcess
from allauth.account.internal.flows.phone_verification import (
    PhoneVerificationStageProcess,
    ChangePhoneVerificationProcess,
)


class PhoneAuthConfirmLoginView(ConfirmLoginCodeView):
    input_class = PhoneAuthLoginInput


class PhoneAuthVerifyView(VerifyPhoneView):
    input_class = PhoneAuthVerifyInput


class PhoneStartInput(Input):
    phone = forms.CharField(max_length=32)

    def clean_phone(self):
        return get_adapter().clean_phone(self.cleaned_data['phone'])


class PhoneConfirmInput(Input):
    code = forms.CharField(required=False, strip=True)


class PhoneRegistrationInput(Input):
    first_name = forms.CharField(max_length=64)
    last_name = forms.CharField(max_length=64)


class PhoneStartView(APIView):
    input_class = PhoneStartInput

    def post(self, request, *_args, **_kwargs):
        if request.user.is_authenticated:
            return APIResponse(request, status=409)
        try:
            start_verification(request, challenge=new_challenge(), phone=self.input.cleaned_data['phone'])
        except RateLimited:
            return RateLimitResponse(request)
        except SmsAeroException, LockError, RuntimeError:
            return APIResponse(request, data={'status': 'unavailable'}, status=503)
        return APIResponse(request, data={'status': 'started'})


class PhoneConfirmView(APIView):
    input_class = PhoneConfirmInput

    def post(self, request, *_args, **_kwargs):
        """Подтверждает номер и начинает вход или регистрацию"""

        if request.user.is_authenticated:
            return APIResponse(request, status=409)
        challenge = request.session.get(SESSION_KEY, '')
        state = cache.get(challenge) if challenge.startswith(CHALLENGE_PREFIX) else None
        if not state:
            return APIResponse(request, data={'status': 'expired'}, status=409)
        try:
            verified = verify_code(request, challenge=challenge, code=self.input.cleaned_data['code'])
        except VerificationPendingError:
            return APIResponse(request, data={'status': 'pending'}, status=202)
        except SmsAeroException, LockError:
            return APIResponse(request, data={'status': 'unavailable'}, status=503)
        if not verified:
            return APIResponse(request, data={'status': 'invalid_code'}, status=400)
        phone = state['phone']
        user = get_user_model().objects.filter(phone=phone).first()
        if user:
            if not user.is_active:
                return APIResponse(request, data={'status': 'forbidden'}, status=403)
            get_adapter().set_phone_verified(user, phone)
            record_authentication(request, user, method='code', phone=phone)
            response = perform_login(request, Login(user=user))
            return AuthenticationResponse.from_response(request, response)
        registration = f'{challenge}:registration'
        cache.set(registration, phone, timeout=settings.PHONE_AUTH_TIMEOUT)
        request.session[REGISTRATION_SESSION_KEY] = registration
        return APIResponse(request, data={'status': 'registration_required'})


class PhoneRegistrationView(APIView):
    input_class = PhoneRegistrationInput

    def get(self, request, *_args, **_kwargs):
        registration = request.session.get(REGISTRATION_SESSION_KEY, '')
        if registration.startswith(CHALLENGE_PREFIX) and cache.get(registration):
            return APIResponse(request, data={'status': 'registration_required'})
        return APIResponse(request, data={'status': 'expired'}, status=409)

    def post(self, request, *_args, **_kwargs):
        """Однократно создаёт пользователя с подтверждённым номером"""

        if request.user.is_authenticated:
            return APIResponse(request, status=409)
        registration = request.session.get(REGISTRATION_SESSION_KEY, '')
        if not registration.startswith(CHALLENGE_PREFIX):
            return APIResponse(request, data={'status': 'expired'}, status=409)
        try:
            with cache.lock(f'{registration}:lock', timeout=90, blocking_timeout=5):
                phone = cache.get(registration)
                if not phone:
                    return APIResponse(request, data={'status': 'expired'}, status=409)
                try:
                    with transaction.atomic():
                        user = get_user_model()(
                            phone=phone, phone_verified_at=timezone.now(), **self.input.cleaned_data
                        )
                        user.set_unusable_password()
                        user.save()
                except IntegrityError:
                    if not get_user_model().objects.filter(phone=phone).exists():
                        raise
                    cache.delete(registration)
                    request.session.pop(REGISTRATION_SESSION_KEY, None)
                    return APIResponse(request, data={'status': 'phone_in_use'}, status=409)
                cache.delete(registration)
                request.session.pop(REGISTRATION_SESSION_KEY, None)
        except LockError:
            return APIResponse(request, data={'status': 'unavailable'}, status=503)
        record_authentication(request, user, method='code', phone=phone)
        response = complete_signup(request, user=user)
        return AuthenticationResponse.from_response(request, response)


def _current_process(request):
    for stage_class, process_class in (
        (LoginByCodeStage, LoginCodeVerificationProcess),
        (PhoneVerificationStage, PhoneVerificationStageProcess),
    ):
        stage = LoginStageController.enter(request, stage_class.key)
        if stage:
            return process_class.resume(stage)
    if request.user.is_authenticated:
        return ChangePhoneVerificationProcess.resume(request)
    return None


@never_cache
@require_GET
def phone_auth_status(request):
    process = _current_process(request)
    challenge = request.session.get(SESSION_KEY) or (process.code if process else '')
    if not challenge.startswith(CHALLENGE_PREFIX):
        return JsonResponse({'status': 'expired'}, status=409)
    try:
        status = verification_status(request, challenge=challenge)
    except SmsAeroException, LockError:
        return JsonResponse({'status': 'unavailable'}, status=503)
    return JsonResponse({'status': status.value})


class PhoneAuthStatusView(APIView):
    def get(self, request, *_args, **_kwargs):
        return phone_auth_status(request)


@csrf_exempt
@require_POST
def smsaero_mobile_id_webhook(_request):
    # Уведомление не доказывает владение номером: статус проверяем только через API провайдера
    return HttpResponse(status=200)
