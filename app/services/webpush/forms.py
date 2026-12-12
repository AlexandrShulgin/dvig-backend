from django import forms
from django.core.validators import URLValidator

from .models import WebPushMailing

from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextareaWidget, UnfoldAdminTextInputWidget


class WebPushMailingForm(forms.ModelForm):
    class Meta:
        model = WebPushMailing
        fields = ('title', 'body', 'url', 'audience')
        widgets = {
            'title': UnfoldAdminTextInputWidget(),
            'body': UnfoldAdminTextareaWidget(attrs={'rows': 5}),
            'url': UnfoldAdminTextInputWidget(attrs={'placeholder': '/admin/ или https://example.com/'}),
            'audience': UnfoldAdminSelectWidget(),
        }

    def clean_url(self):
        url = self.cleaned_data['url'].strip()
        if url and not url.startswith('/'):
            URLValidator(schemes=('http', 'https'))(url)
        return url
