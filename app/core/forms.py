from django import forms
from django.urls import reverse
from django.utils.html import format_html

from .models import User, MailImportRoute, phone_to_username
from .mail_imports import get_mail_import_processors

from unfold.forms import UserCreationForm
from unfold.widgets import (
    INPUT_CLASSES,
    UnfoldAdminSelectWidget,
    UnfoldAdminSelect2Widget,
    UnfoldAdminTextInputWidget,
    UnfoldAdminImageFieldWidget,
)

from allauth.socialaccount import providers
from allauth.account.adapter import get_adapter
from allauth.socialaccount.admin import SocialAppForm
from allauth.socialaccount.models import SocialApp


class DevPhoneAuthResetForm(forms.Form):
    phone = forms.CharField(
        label='Номер телефона', max_length=64, widget=forms.TextInput(attrs={'placeholder': '+79991234567'})
    )
    ip = forms.GenericIPAddressField(label='IP тестового клиента', required=False, unpack_ipv4=True)

    def clean_phone(self):
        return get_adapter().clean_phone(self.cleaned_data['phone'])


class UserAdminCreationForm(UserCreationForm):
    def __init__(self, *args, **kwargs):
        """Заполняет choices из реестра, чтобы в admin нельзя было сохранить неизвестный обработчик"""

        super().__init__(*args, **kwargs)
        self.fields['username'].required = False
        self.fields['usable_password'].initial = 'false'

    def clean(self):
        cleaned_data = super().clean()
        username = cleaned_data.get('username')
        phone_username = phone_to_username(cleaned_data.get('phone'))

        if (
            username
            and phone_username
            and phone_to_username(username) == phone_username
            and not any(char.isalpha() for char in username)
        ):
            cleaned_data['username'] = phone_username

        return cleaned_data


class MailImportRouteAdminForm(forms.ModelForm):
    processor = forms.ChoiceField(label='Обработчик', widget=UnfoldAdminSelectWidget)
    supplier_warehouse = forms.ChoiceField(label='Склад поставщика', required=False, widget=UnfoldAdminSelect2Widget)

    class Media:
        js = ('core/js/mail-import-route.js',)

    class Meta:
        model = MailImportRoute
        fields = (
            'name',
            'mailbox',
            'processor',
            'supplier_warehouse',
            'is_active',
            'allowed_senders',
            'subject_pattern',
            'attachment_pattern',
            'config',
            'latest_only',
            'max_attachment_size_mb',
            'retention_days',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['processor'].choices = [
            (slug, processor_cls.__doc__.strip() if processor_cls.__doc__ else slug)
            for slug, processor_cls in get_mail_import_processors().items()
        ]
        processor_slug = self.data.get(self.add_prefix('processor')) if self.is_bound else self.initial.get('processor')
        processor = get_mail_import_processors().get(processor_slug)
        warehouse_field = self.fields['supplier_warehouse']
        warehouse_field.widget.attrs['data-choices-url'] = reverse('admin:core_mailimportroute_warehouse_choices')
        warehouse_field.choices = [('', 'Выберите склад')]
        if processor and processor.warehouse_model:
            warehouse_field.choices += processor.warehouse_choices()
        config = self.initial.get('config') or {}
        if isinstance(config, dict):
            self.initial['supplier_warehouse'] = config.get('warehouse_id', '')
        refresh_url = ''
        if processor and processor.warehouse_refresh_etl:
            refresh_url = reverse('admin:etl_etl_run', args=(processor.warehouse_refresh_etl,))
        warehouse_field.help_text = format_html(
            '<a id="warehouse-refresh-link" href="{}" target="_blank" rel="noopener" {}>Обновить склады</a>',
            refresh_url,
            '' if refresh_url else 'hidden',
        )
        self.fields['config'].help_text = 'Дополнительные параметры обработчика. Склад задаётся отдельным полем.'

    def clean(self):
        cleaned = super().clean()
        processor = get_mail_import_processors().get(cleaned.get('processor'))
        config = cleaned.get('config')
        if config is None:
            config = {}
        if not isinstance(config, dict):
            self.add_error('config', 'Конфигурация обработчика должна быть JSON-объектом')
            return cleaned
        config = config.copy()
        if processor and processor.warehouse_model:
            warehouse_id = cleaned.get('supplier_warehouse')
            if warehouse_id:
                config['warehouse_id'] = int(warehouse_id)
            elif (
                self.add_prefix('supplier_warehouse') in self.data
                or cleaned.get('processor') != self.instance.processor
            ):
                self.add_error('supplier_warehouse', 'Выберите склад поставщика')
        cleaned['config'] = config
        return cleaned


class UnfoldSocialAppForm(SocialAppForm, forms.ModelForm):
    class Meta:
        model = SocialApp
        exclude: list[str] = []
        widgets = {
            'key': UnfoldAdminTextInputWidget(),
            'secret': UnfoldAdminTextInputWidget(),
            'client_id': UnfoldAdminTextInputWidget(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['provider'] = forms.ChoiceField(
            choices=providers.registry.as_choices(),
            widget=UnfoldAdminSelectWidget(),
            label='Провайдер',
            help_text='Выберите провайдера соц. сети для этого приложения',
        )


class ProfileForm(forms.ModelForm):
    """Личный профиль сотрудника: ФИО, дата рождения, пол и аватар.

    Используется на кастомной странице /admin/profile/. Правит только «безопасные»
    поля самого пользователя (без прав, флагов и логина), поэтому её может
    сохранять любой залогиненный сотрудник для себя.
    """

    class Meta:
        model = User
        fields = ('last_name', 'first_name', 'middle_name', 'birthday', 'gender', 'avatar')
        widgets = {
            'last_name': UnfoldAdminTextInputWidget(),
            'first_name': UnfoldAdminTextInputWidget(),
            'middle_name': UnfoldAdminTextInputWidget(),
            'gender': UnfoldAdminSelectWidget(),
            'avatar': UnfoldAdminImageFieldWidget(),
            # Нативный HTML5-датапикер со стилями Unfold — без зависимости от JS-календаря админки
            'birthday': forms.DateInput(
                attrs={'type': 'date', 'class': ' '.join(INPUT_CLASSES)},
                format='%Y-%m-%d',
            ),
        }

    # Поля, которые сотрудник может указать только один раз (пол, дата рождения).
    # После заполнения они блокируются в этой форме; в админке — без ограничений.
    ONCE_ONLY_FIELDS = ('gender', 'birthday')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['last_name'].required = True
        self.fields['first_name'].required = True

        for name in self.ONCE_ONLY_FIELDS:
            if getattr(self.instance, name, None) is not None:
                # disabled=True не только рендерит поле неактивным, но и игнорирует
                # присланное значение — сохраняется initial из БД, подмена невозможна.
                self.fields[name].disabled = True
                self.fields[name].help_text = 'Уже указано — изменить нельзя'
            else:
                self.fields[name].help_text = 'Указывается только один раз'


class AccountSignupForm(forms.Form):
    """Форма регистраций через Django All Auth"""

    last_name = forms.CharField(label='Фамилия', max_length=64, required=True)
    first_name = forms.CharField(label='Имя', max_length=64, required=True)
    middle_name = forms.CharField(label='Отчество', max_length=64, required=False)

    def signup(self, request, user):
        user.middle_name = self.cleaned_data.get('middle_name', '')
        user.save(update_fields=('middle_name',))


# Импорт намеренно внизу: allauth.account.forms при загрузке резолвит
# ACCOUNT_SIGNUP_FORM_CLASS ('core.forms.AccountSignupForm'), поэтому импортировать
# его до определения AccountSignupForm нельзя — иначе ImproperlyConfigured.
from allauth.account.forms import ChangePasswordForm  # noqa: E402


class UnfoldChangePasswordForm(ChangePasswordForm):
    """Форма смены пароля allauth с полями в стилях Unfold.

    Базовая allauth-форма использует собственные виджеты без классов Unfold,
    поэтому доклеиваем INPUT_CLASSES к каждому полю, чтобы дизайн совпадал
    с остальной админкой.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        input_class = ' '.join(INPUT_CLASSES)
        for field in self.fields.values():
            existing = field.widget.attrs.get('class', '')
            field.widget.attrs['class'] = f'{existing} {input_class}'.strip()

        # Заменяем длинный список правил zxcvbn короткой подсказкой. Сами ошибки
        # («слишком простой пароль» и т.п.) валидатор всё равно вернёт как ошибки
        # поля при отправке формы — они рендерятся отдельно от help_text.
        self.fields['oldpassword'].help_text = ''
        self.fields['password1'].help_text = 'Минимум 8 символов, не слишком простой и не похожий на ваши данные'
        self.fields['password2'].help_text = ''
