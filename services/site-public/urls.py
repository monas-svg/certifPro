from django.urls import path, include
from langswitch import set_lang

urlpatterns = [
    path("lang/<str:code>/", set_lang),
    path("", include("public.urls")),
]
