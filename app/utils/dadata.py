from django.conf import settings

from dadata import Dadata


dadata: Dadata = Dadata(token=settings.DADATA_API_TOKEN, secret=settings.DADATA_API_SECRET)
