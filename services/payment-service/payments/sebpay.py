import time
"""Intégration SebPay (checkout hébergé v2) : session, lecture, webhook signé."""
import hashlib
import hmac
import json
import logging
import os
from urllib.parse import quote

import requests
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

import events
from .models import Paiement

log = logging.getLogger(__name__)

SANDBOX_URL = "https://api.sandbox.sebpay.bj/api/v1"
LIVE_URL = "https://newapi.sebpay.bj/api/v1"


class SebPayError(Exception):
    """Erreur d'appel à l'API SebPay."""


def _currency():
    return os.environ.get("SEBPAY_CURRENCY", "XAF").strip().upper() or "XAF"


def _unwrap(data):
    if not isinstance(data, dict):
        return {}
    inner = data.get("data")
    return inner if isinstance(inner, dict) else data


class SebPayProvider:
    name = "sebpay"

    def _keys(self):
        return (os.environ.get("SEBPAY_PUBLIC_KEY", "").strip(),
                os.environ.get("SEBPAY_SECRET_KEY", "").strip())

    def _base_url(self):
        override = os.environ.get("SEBPAY_API_URL", "").strip().rstrip("/")
        if override:
            return override
        public, _ = self._keys()
        return SANDBOX_URL if public.startswith("pk_test_") else LIVE_URL

    def _site_url(self):
        return (os.environ.get("SEBPAY_SITE_URL") or os.environ.get("KPAY_SITE_URL")
                or os.environ.get("SITE_URL", "")).strip().rstrip("/")

    def _request(self, method, path, timeout=15, **kwargs):
        public, secret = self._keys()
        if not public or not secret:
            raise SebPayError("clés SebPay non configurées")
        headers = {"X-Public-Key": public, "X-Secret-Key": secret, "Accept": "application/json"}
        for attempt in range(3):  # 3 essais max : site-public coupe à 10 s
            try:
                r = requests.request(method, f"{self._base_url()}{path}",
                                     headers=headers, timeout=timeout, **kwargs)
            except requests.RequestException as exc:
                raise SebPayError(f"SebPay injoignable : {exc}") from exc
            try:
                data = r.json()
            except ValueError:
                data = {}
            err = data.get("errors") if isinstance(data, dict) else None
            if (r.status_code == 409 and isinstance(err, dict)
                    and err.get("code") == "REQUEST_IN_PROGRESS" and attempt < 2):
                time.sleep(min(float(err.get("retry_after") or 2), 3))
                continue
            break
        if r.status_code >= 400:
            raise SebPayError(f"SebPay a répondu {r.status_code} : {str(data)[:300]}")
        return data

    def create_session(self, *, commande_ref, external_reference, montant_xaf, email, metier_slug):
        site = self._site_url()
        if not site.startswith("https://"):
            raise SebPayError("SEBPAY_SITE_URL doit être une adresse https")
        body = {
            "amount": int(montant_xaf),
            "currency": _currency(),
            "redirect_url": f"{site}/succes/{commande_ref}/",
            "callback_url": f"{site}/api/payments/webhook/sebpay/",
            "external_reference": external_reference,
            "customer_email": email,
            "metadata": {"commande_ref": commande_ref, "metier_slug": metier_slug},
        }
        session = _unwrap(self._request("POST", "/checkout/sessions", json=body))
        if not session.get("id") or not session.get("checkout_url"):
            raise SebPayError(f"réponse SebPay inattendue : {str(session)[:300]}")
        return session

    def get_session(self, id_or_reference):
        path = f"/checkout/sessions/{quote(str(id_or_reference), safe='')}"
        return _unwrap(self._request("GET", path, timeout=8))


sebpay = SebPayProvider()


def verify_signature(raw_body, signature):
    secret = os.environ.get("SEBPAY_SECRET_KEY", "").strip()
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature.strip().lower().encode("utf-8"), expected.encode("utf-8"))


def apply_session(commande_ref, session):
    """Applique l'état d'une session SebPay (lue chez SebPay) au paiement. Idempotent."""
    with transaction.atomic():
        paiement = Paiement.objects.select_for_update().get(commande_ref=commande_ref)
        if paiement.statut == "confirme":
            return paiement

        tx_status = str(session.get("transaction_status") or "").lower()
        sess_status = str(session.get("status") or "").lower()
        payload = dict(paiement.payload or {})
        payload["sebpay_last"] = {k: session.get(k) for k in (
            "id", "status", "transaction_id", "transaction_status",
            "amount", "currency", "external_reference")}

        if tx_status == "approved":
            try:
                montant_ok = float(session.get("amount")) == float(paiement.montant_xaf)
            except (TypeError, ValueError):
                montant_ok = False
            devise_ok = str(session.get("currency") or "").upper() == _currency()
            if not (montant_ok and devise_ok):
                log.error("SebPay : montant ou devise incohérents pour %s (%s %s)",
                          commande_ref, session.get("amount"), session.get("currency"))
                payload["sebpay_mismatch"] = True
                paiement.payload = payload
                paiement.save(update_fields=["payload", "maj_le"])
                return paiement

            paiement.statut = "confirme"
            paiement.transaction_id = str(session.get("transaction_id") or paiement.transaction_id)[:64]
            paiement.payload = payload
            paiement.save(update_fields=["statut", "transaction_id", "payload", "maj_le"])
            # publish() renvoie False après ses tentatives : on annule alors la transaction.
            if not events.publish("payment.confirmed", {
                "commande_ref": paiement.commande_ref,
                "transaction_id": paiement.transaction_id,
                "montant_xaf": paiement.montant_xaf,
            }):
                raise RuntimeError("publication RabbitMQ impossible")
            return paiement

        if sess_status == "expired":
            paiement.statut = "echoue"
        paiement.payload = payload
        paiement.save(update_fields=["statut", "payload", "maj_le"])
        return paiement


@csrf_exempt
@require_POST
def sebpay_webhook(request):
    """Signature HMAC-SHA256 obligatoire, puis relecture de la session avant de confirmer."""
    if not os.environ.get("SEBPAY_SECRET_KEY", "").strip():
        log.error("SEBPAY_SECRET_KEY non configurée : webhook refusé")
        return JsonResponse({"detail": "webhook non configuré"}, status=503)

    raw = request.body
    if not verify_signature(raw, request.headers.get("X-SebPay-Signature", "")):
        return JsonResponse({"detail": "signature invalide"}, status=401)

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"detail": "corps invalide"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"detail": "corps invalide"}, status=400)

    external = str(payload.get("external_reference") or "")
    ref = external.split("-R")[0]
    if not ref:
        return JsonResponse({"detail": "external_reference manquante"}, status=400)

    try:
        paiement = Paiement.objects.get(commande_ref=ref)
    except Paiement.DoesNotExist:
        log.warning("Webhook SebPay pour une commande inconnue : %s", ref)
        return JsonResponse({"status": "unknown_order"}, status=404)

    if paiement.statut == "confirme":
        return JsonResponse({"status": "already_confirmed"})

    sid = str(payload.get("checkout_session_id")
              or (paiement.payload or {}).get("sebpay_session_id") or external)
    try:
        session = sebpay.get_session(sid)
    except SebPayError as exc:
        log.error("SebPay : lecture de session impossible pour %s : %s", ref, exc)
        return JsonResponse({"detail": "vérification impossible"}, status=503)

    if str(session.get("external_reference") or "").split("-R")[0] != ref:
        log.error("SebPay : session incohérente pour %s", ref)
        return JsonResponse({"detail": "session incohérente"}, status=409)

    try:
        apply_session(ref, session)
    except Exception:
        log.exception("SebPay : confirmation impossible pour %s", ref)
        return JsonResponse({"detail": "traitement impossible"}, status=503)
    return JsonResponse({"status": "ok"})
