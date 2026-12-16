import logging, smtplib, time, requests
from django.conf import settings
from django.core.mail import send_mail
from .models import Livraison
import events
log = logging.getLogger(__name__)

MAX_TENTATIVES = 8
SMTP_DELAIS = (3, 10, 30)  # pauses (s) entre les essais immédiats

def _fetch_order(ref):
    r = requests.get(f"{settings.ORDER_URL}/api/internal/orders/{ref}/",
                     headers={"X-Service-Token": settings.SERVICE_TOKEN}, timeout=10)
    r.raise_for_status(); return r.json()

def _fetch_ressources(slug):
    r = requests.get(f"{settings.CATALOG_URL}/api/internal/metiers/{slug}/ressources/",
                     headers={"X-Service-Token": settings.SERVICE_TOKEN}, timeout=10)
    r.raise_for_status(); return r.json()

def _build_body(order, ressources):
    lignes = [f"- [{r['type']}] {r['titre']}\n  {r['url']}"
              for r in ressources["ressources"]]
    return (f"Bonjour {order['client']['prenom']},\n\n"
            f"Merci pour votre achat du pack « {ressources['metier']['nom']} ».\n"
            f"Voici vos liens :\n\n" + "\n".join(lignes) +
            "\n\nÀ bientôt sur Certifpro.\n")

def _send_with_retry(**kwargs):
    for i in range(len(SMTP_DELAIS) + 1):
        try:
            return send_mail(**kwargs)
        except (smtplib.SMTPException, OSError) as exc:
            if i == len(SMTP_DELAIS):
                raise
            log.warning("SMTP essai %s échoué (%s), nouvel essai dans %ss",
                        i + 1, exc, SMTP_DELAIS[i])
            time.sleep(SMTP_DELAIS[i])

def handle_payment_confirmed(payload):
    ref = payload["commande_ref"]
    log.info("delivery: %s", ref)

    livraison, _ = Livraison.objects.get_or_create(
        commande_ref=ref,
        defaults={"email_destinataire": "", "statut": "en_attente"},
    )
    if livraison.statut == "envoyee":
        return

    try:
        order = _fetch_order(ref)
        email = order["client"]["email"]
        ressources = _fetch_ressources(order["metier_slug"])
        _send_with_retry(
            subject=f"Vos liens Certifpro — {ressources['metier']['nom']}",
            message=_build_body(order, ressources),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            fail_silently=False,
        )
    except Exception as exc:
        livraison.tentatives += 1
        livraison.statut = "echouee"
        livraison.derniere_erreur = str(exc)[:1000]
        livraison.save(update_fields=["statut", "tentatives", "derniere_erreur", "maj_le"])
        raise

    livraison.email_destinataire = email
    livraison.statut = "envoyee"
    livraison.tentatives += 1
    livraison.derniere_erreur = ""
    livraison.save(update_fields=["email_destinataire", "statut", "tentatives",
                                  "derniere_erreur", "maj_le"])
    try:
        events.publish("delivery.sent", {"commande_ref": ref, "email": email})
    except Exception:
        log.exception("delivery.sent non publié pour %s (le mail, lui, est parti)", ref)
