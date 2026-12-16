from django.http import HttpResponseRedirect
from django.utils.http import url_has_allowed_host_and_scheme

LANGUAGES = [("fr", "Français"), ("en", "English"), ("es", "Español"), ("pt", "Português")]
CODES = {c for c, _ in LANGUAGES}
DEFAULT = "fr"
COOKIE = "certifpro_lang"

TRANSLATIONS = {
    "fr": {
        "language": "Langue",
        "nav_home": "Accueil",
        "nav_resend": "Renvoyer mes liens",
        "nav_about": "À propos",
        "nav_contact": "Contact",
        "footer_privacy": "Confidentialité",
        "footer_terms": "Conditions d’utilisation",
        "rights": "Tous droits réservés.",
    },
    "en": {
        "language": "Language",
        "nav_home": "Home",
        "nav_resend": "Resend my links",
        "nav_about": "About",
        "nav_contact": "Contact",
        "footer_privacy": "Privacy",
        "footer_terms": "Terms of use",
        "rights": "All rights reserved.",
    },
    "es": {
        "language": "Idioma",
        "nav_home": "Inicio",
        "nav_resend": "Reenviar mis enlaces",
        "nav_about": "Acerca de",
        "nav_contact": "Contacto",
        "footer_privacy": "Privacidad",
        "footer_terms": "Condiciones de uso",
        "rights": "Todos los derechos reservados.",
    },
    "pt": {
        "language": "Idioma",
        "nav_home": "Início",
        "nav_resend": "Reenviar meus links",
        "nav_about": "Sobre",
        "nav_contact": "Contato",
        "footer_privacy": "Privacidade",
        "footer_terms": "Termos de uso",
        "rights": "Todos os direitos reservados.",
    },
}


import importlib
import pathlib

# Chaque lot de traductions vit dans un fichier tr_*.py exposant STRINGS = {"fr": {...}, ...}
for _f in sorted(pathlib.Path(__file__).parent.glob("tr_*.py")):
    _mod = importlib.import_module(_f.stem)
    for _code, _strings in _mod.STRINGS.items():
        TRANSLATIONS.setdefault(_code, {}).update(_strings)


class _T(dict):
    """Clé absente dans une langue : on retombe sur le français."""
    def __missing__(self, key):
        return TRANSLATIONS[DEFAULT].get(key, "")


_TABLES = {c: _T(TRANSLATIONS[c]) for c in CODES}


def get_lang(request):
    code = request.COOKIES.get(COOKIE)
    if code in CODES:
        return code
    for part in request.META.get("HTTP_ACCEPT_LANGUAGE", "").split(","):
        c = part.split(";")[0].strip()[:2].lower()
        if c in CODES:
            return c
    return DEFAULT


def context(request):
    lang = get_lang(request)
    return {"lang": lang, "t": _TABLES[lang], "languages": LANGUAGES}


def set_lang(request, code):
    if code not in CODES:
        code = DEFAULT
    nxt = request.META.get("HTTP_REFERER", "/")
    if not url_has_allowed_host_and_scheme(
        nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        nxt = "/"
    resp = HttpResponseRedirect(nxt)
    resp.set_cookie(COOKIE, code, max_age=60 * 60 * 24 * 365, samesite="Lax", httponly=True)
    return resp
