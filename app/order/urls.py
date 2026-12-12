from django.urls import path

from . import views


urlpatterns = [
    path('<int:order_id>/', views.public_order_page, name='public_order_page'),
]
