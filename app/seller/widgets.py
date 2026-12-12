from django import forms
from django.utils.html import format_html


class StarRatingWidget(forms.RadioSelect):
    template_name = 'admin/seller/widgets/star_rating.html'

    def __init__(self, attrs=None):
        super().__init__(attrs, choices=[(rating, str(rating)) for rating in range(5, 0, -1)])

    class Media:
        css = {'all': ('seller/css/star_rating.css',)}


def rating_stars(rating):
    return format_html(
        '<span class="text-amber-500" role="img" aria-label="{} из 5">{}{}</span>',
        rating,
        '★' * rating,
        '☆' * (5 - rating),
    )
