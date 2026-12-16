import logging, os
from datetime import timedelta
from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand
from django.utils import timezone
from delivery.models import Livraison
from delivery.tasks import handle_payment_confirmed, MAX_TENTATIVES

log = logging.getLogger(__name__)

def attente(tentatives):
    # 2, 4, 8, 16, 32 puis 60 min entre deux relances
    return timedelta(minutes=min(2 ** (tentatives + 1), 60))

class Command(BaseCommand):
    help = "Relance les livraisons échouées ou bloquées (plafond MAX_TENTATIVES)"

    def handle(self, *args, **opts):
        now = timezone.now()
        qs = Livraison.objects.exclude(statut="envoyee").filter(tentatives__lt=MAX_TENTATIVES)
        for l in qs:
            if now - l.maj_le < attente(l.tentatives):
                continue
            try:
                handle_payment_confirmed({"commande_ref": l.commande_ref})
            except Exception as exc:
                log.warning("relance %s échouée: %s", l.commande_ref, exc)
            l.refresh_from_db()
            self.stdout.write(f"{l.commande_ref} -> {l.statut} (tentatives={l.tentatives})")
            if l.statut != "envoyee" and l.tentatives >= MAX_TENTATIVES:
                self.alerter(l)

    def alerter(self, l):
        log.error("ALERTE livraison abandonnée: %s (%s) %s",
                  l.commande_ref, l.email_destinataire or "email inconnu", l.derniere_erreur[:200])
        dest = os.environ.get("ALERT_EMAIL") or settings.EMAIL_HOST_USER
        try:
            send_mail(
                subject=f"[Certifpro] Livraison non envoyée : {l.commande_ref}",
                message=(f"Commande {l.commande_ref}\nClient : {l.email_destinataire or 'inconnu'}\n"
                         f"Tentatives : {l.tentatives}\nDernière erreur : {l.derniere_erreur}\n"),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[dest], fail_silently=False)
        except Exception:
            log.exception("alerte mail impossible pour %s", l.commande_ref)
