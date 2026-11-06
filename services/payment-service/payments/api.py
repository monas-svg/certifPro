import hashlib
import hmac
import json
import logging
import os
from datetime import timezone as dt_timezone, timedelta

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.response import Response

from .kpay import KPayError, KPayProvider
from .models import Paiement
from .sebpay import SebPayError, apply_session, sebpay as sebpay_provider
import events

log = logging.getLogger(__name__)
provider = KPayProvider()


def _active_provider():
    name = os.environ.get("PAYMENT_PROVIDER", "kpay").strip().lower()
    return name if name in {"kpay", "sebpay"} else "kpay"


class InitiateSerializer(serializers.Serializer):
    commande_ref = serializers.CharField(max_length=32)
    operateur = serializers.CharField(max_length=20, required=False, allow_blank=True, default="kpay")
    montant_xaf = serializers.IntegerField(min_value=1)
    email = serializers.EmailField()
    metier_slug = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")


class PaiementSerializer(serializers.ModelSerializer):
    class Meta:
        model = Paiement
        fields = ["commande_ref", "operateur", "montant_xaf", "transaction_id", "statut", "cree_le", "maj_le"]


def _reusable(paiement, name):
    """Une session déjà créée peut être reprise si c'est le même fournisseur et si elle n'a pas expiré."""
    payload = paiement.payload or {}
    if not payload.get("checkout_url") or payload.get("provider") != name:
        return False
    if name == "sebpay":
        expires = parse_datetime(str(payload.get("sebpay_expires_at") or ""))
        if not expires:
            return False
        if timezone.is_naive(expires):
            expires = expires.replace(tzinfo=dt_timezone.utc)
        return expires > timezone.now() + timedelta(minutes=2)
    return True


@api_view(["POST"])
def initiate(request):
    ser = InitiateSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    d = ser.validated_data
    name = _active_provider()

    paiement, created = Paiement.objects.get_or_create(
        commande_ref=d["commande_ref"],
        defaults={
            "operateur": name,
            "montant_xaf": d["montant_xaf"],
            "statut": "initie",
        },
    )

    if not created and paiement.statut == "confirme":
        return Response({"detail": "déjà payé", "transaction_id": paiement.transaction_id}, status=409)

    if not created and paiement.statut in {"en_attente", "initie"} and _reusable(paiement, name):
        return Response({"transaction_id": paiement.transaction_id,
                         "checkout_url": paiement.payload["checkout_url"]}, status=200)

    try:
        if name == "sebpay":
            previous = paiement.payload or {}
            attempt = int(previous.get("sebpay_attempt", -1)) + 1
            external = paiement.commande_ref if attempt == 0 else f"{paiement.commande_ref}-R{attempt}"
            session = sebpay_provider.create_session(
                commande_ref=paiement.commande_ref,
                external_reference=external,
                montant_xaf=paiement.montant_xaf,
                email=d["email"],
                metier_slug=d["metier_slug"],
            )
            res = {"transaction_id": str(session["id"])[:64], "checkout_url": session["checkout_url"]}
            payload = {
                "provider": "sebpay",
                "checkout_url": session["checkout_url"],
                "sebpay_session_id": str(session["id"]),
                "sebpay_expires_at": session.get("expires_at") or "",
                "sebpay_attempt": attempt,
            }
        else:
            res = provider.initiate(
                commande_ref=paiement.commande_ref,
                montant_xaf=paiement.montant_xaf,
                metier_slug=d["metier_slug"],
            )
            payload = {"checkout_url": res["checkout_url"], "provider": "kpay"}
    except (KPayError, SebPayError) as exc:
        log.error("%s initiate a échoué pour %s : %s", name, paiement.commande_ref, exc)
        return Response({"detail": "paiement indisponible"}, status=502)

    paiement.operateur = name
    paiement.transaction_id = res["transaction_id"]
    paiement.statut = "en_attente"
    paiement.payload = payload
    paiement.save(update_fields=["operateur", "transaction_id", "statut", "payload", "maj_le"])
    events.publish("payment.initiated", {
        "commande_ref": paiement.commande_ref,
        "transaction_id": paiement.transaction_id,
    })
    return Response(
        {"transaction_id": paiement.transaction_id, "checkout_url": res["checkout_url"]},
        status=201,
    )


def _signature_ok(raw_body, signature):
    secret = os.environ.get("KPAY_WEBHOOK_SECRET", "").strip()
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature.strip().lower(), expected)


@csrf_exempt
@require_POST
def kpay_webhook(request):
    """Seul point qui confirme un paiement : signature HMAC-SHA256 obligatoire."""
    if not os.environ.get("KPAY_WEBHOOK_SECRET", "").strip():
        log.error("KPAY_WEBHOOK_SECRET non configuré : webhook refusé")
        return JsonResponse({"detail": "webhook non configuré"}, status=503)

    raw = request.body
    if not _signature_ok(raw, request.headers.get("X-KPAY-Signature", "")):
        return JsonResponse({"detail": "signature invalide"}, status=401)

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"detail": "corps invalide"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"detail": "corps invalide"}, status=400)

    event = str(payload.get("event") or request.headers.get("X-KPAY-Event", ""))
    if not event.startswith("payment."):
        return JsonResponse({"status": "ignored"})

    if os.environ.get("KPAY_API_KEY", "").startswith("kpay_live_") and payload.get("isTest") is True:
        log.warning("Webhook de test ignoré en production")
        return JsonResponse({"status": "ignored_test"})

    ref = str(payload.get("externalId") or "")
    statut_kpay = str(payload.get("status") or "").upper()
    if not ref or statut_kpay not in {"COMPLETED", "FAILED", "CANCELLED"}:
        return JsonResponse({"detail": "externalId ou status invalide"}, status=400)

    with transaction.atomic():
        try:
            paiement = Paiement.objects.select_for_update().get(commande_ref=ref)
        except Paiement.DoesNotExist:
            log.warning("Webhook KPay pour une commande inconnue : %s", ref)
            return JsonResponse({"status": "unknown_order"}, status=404)

        if paiement.statut == "confirme":
            return JsonResponse({"status": "already_confirmed"})

        paiement.payload = {**(paiement.payload or {}), "kpay_event": payload}
        paiement.statut = "confirme" if statut_kpay == "COMPLETED" else "echoue"
        paiement.save(update_fields=["statut", "payload", "maj_le"])

        # Publié avant le commit : si la publication échoue, rien n'est enregistré,
        # le webhook renvoie une erreur 5xx et KPay réessaie.
        if paiement.statut == "confirme":
            events.publish("payment.confirmed", {
                "commande_ref": paiement.commande_ref,
                "transaction_id": paiement.transaction_id,
                "montant_xaf": paiement.montant_xaf,
            })

    return JsonResponse({"status": "ok"})


@api_view(["GET"])
def get_paiement(request, commande_ref):
    try:
        p = Paiement.objects.get(commande_ref=commande_ref)
    except Paiement.DoesNotExist:
        return Response({"detail": "introuvable"}, status=404)

    payload = p.payload or {}
    if p.statut == "en_attente" and payload.get("provider") == "sebpay" and payload.get("sebpay_session_id"):
        try:
            p = apply_session(p.commande_ref, sebpay_provider.get_session(payload["sebpay_session_id"]))
        except Exception:
            log.exception("SebPay : vérification au retour impossible pour %s", commande_ref)
    return Response(PaiementSerializer(p).data)
