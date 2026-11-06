"""Adaptateur KPay (KPAY-NOW) : paiement par page hébergée (mode GATEWAY).

Le client choisit son moyen de paiement sur la page de KPay : aucune donnée
de paiement ne transite par ce serveur. Une commande n'est confirmée que par
le webhook signé (voir api.kpay_webhook), jamais par ce module.
"""
import logging
import os

import requests

log = logging.getLogger(__name__)


class KPayError(Exception):
    pass


class KPayProvider:
    def __init__(self):
        self.base_url = os.environ.get("KPAY_BASE_URL", "https://admin.kpay.site").strip().rstrip("/")
        self.api_key = os.environ.get("KPAY_API_KEY", "").strip()
        self.secret_key = os.environ.get("KPAY_SECRET_KEY", "").strip()
        self.site_url = os.environ.get("KPAY_SITE_URL", "https://certifpro.site").strip().rstrip("/")

    def _headers(self):
        headers = {"Accept": "application/json", "Content-Type": "application/json", "X-API-Key": self.api_key}
        if self.secret_key:
            headers["X-Secret-Key"] = self.secret_key
        return headers

    def initiate(self, *, commande_ref, montant_xaf, metier_slug=""):
        if not self.api_key:
            raise KPayError("KPAY_API_KEY non configurée")
        retour = f"{self.site_url}/succes/{commande_ref}/"
        annulation = f"{self.site_url}/metier/{metier_slug}/formulaire/" if metier_slug else f"{self.site_url}/"
        payload = {
            "amount": int(montant_xaf),
            "currency": "XAF",
            "externalId": commande_ref,
            "description": f"Pack Certifpro {commande_ref}",
            "returnUrl": retour,
            "successUrl": retour,
            "cancelUrl": annulation,
        }
        try:
            resp = requests.post(f"{self.base_url}/api/v1/payments/init", json=payload, headers=self._headers(), timeout=20)
        except requests.RequestException as exc:
            raise KPayError(f"KPay injoignable : {exc}") from exc
        if resp.status_code not in (200, 201):
            raise KPayError(f"KPay a répondu {resp.status_code} : {resp.text[:300]}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise KPayError("Réponse KPay illisible") from exc
        url = data.get("gatewayUrl") or ""
        tx = data.get("reference") or data.get("id")
        if not url.startswith("https://") or not tx:
            raise KPayError("Réponse KPay incomplète (gatewayUrl ou référence manquante)")
        return {"transaction_id": tx, "checkout_url": url}
