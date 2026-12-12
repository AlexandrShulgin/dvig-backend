from django.urls import path

from . import views


urlpatterns = [
    path('<int:pickup_point_id>/', views.pvz_page, name='pvz_page'),
    path('<int:pickup_point_id>/pay/', views.pvz_pay, name='pvz_pay'),
    path('<int:pickup_point_id>/return/', views.pvz_return, name='pvz_return'),
]
