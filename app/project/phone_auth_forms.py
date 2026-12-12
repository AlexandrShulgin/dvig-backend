from django.http import HttpResponseRedirect
from django.core.exceptions import ValidationError

from smsaero import SmsAeroException
from redis.exceptions import LockError

from project.phone_auth import verify_code, CHALLENGE_PREFIX, VerificationPendingError

from allauth.core import context
from allauth.account.forms import VerifyPhoneForm, ConfirmLoginCodeForm
from allauth.account.adapter import get_adapter
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.headless.internal.restkit.inputs import Input
from allauth.headless.internal.restkit.response import APIResponse
from allauth.account.internal.flows.phone_verification import phone_already_exists


class PhoneAuthCodeMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_phone_auth = bool(self.expected_code and self.expected_code.startswith(CHALLENGE_PREFIX))
        if self.is_phone_auth:
            # Пустой код позволяет завершить уже подтверждённый SIM-PUSH
            self.fields['code'].required = False
            self.fields['code'].widget.attrs.update(inputmode='numeric', maxlength=6, pattern='[0-9]{6}')

    def clean_code(self):
        if not self.is_phone_auth:
            return super().clean_code()
        code = self.cleaned_data.get('code', '')
        try:
            verified = verify_code(context.request, challenge=self.expected_code, code=code)
        except VerificationPendingError:
            request = context.request
            if hasattr(request.allauth, 'headless'):
                response = APIResponse(request, data={'phone_auth_status': 'pending'}, status=202)
            else:
                response = HttpResponseRedirect(request.get_full_path())
            raise ImmediateHttpResponse(response) from None
        except SmsAeroException, LockError:
            raise ValidationError('Сервис подтверждения временно недоступен. Попробуйте позже') from None
        if not verified:
            raise get_adapter().validation_error('incorrect_code')
        return code


class PhoneAuthLoginForm(PhoneAuthCodeMixin, ConfirmLoginCodeForm):
    pass


class PhoneAuthVerifyForm(PhoneAuthCodeMixin, VerifyPhoneForm):
    def clean_code(self):
        if self.is_phone_auth:
            phone_already_exists(self.user, self.phone, always_raise=True)
        return super().clean_code()


class PhoneAuthLoginInput(PhoneAuthLoginForm, Input):
    pass


class PhoneAuthVerifyInput(PhoneAuthVerifyForm, Input):
    pass
