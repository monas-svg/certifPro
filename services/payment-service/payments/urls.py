from django.urls import path
from .api import initiate, kpay_webhook, get_paiement
from .sebpay import sebpay_webhook
urlpatterns = [
    path("api/payments/initiate/", initiate),
    path("api/payments/webhook/kpay/", kpay_webhook),
    path("api/payments/webhook/sebpay/", sebpay_webhook),
    path("api/payments/<str:commande_ref>/", get_paiement),
]
