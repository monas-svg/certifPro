from django import template
from names_metiers import METIERS

register = template.Library()


@register.simple_tag(takes_context=True)
def metier_name(context, slug, default):
    """Nom du métier dans la langue du visiteur ; sinon le nom du catalogue (français)."""
    lang = context.get("lang", "fr")
    return METIERS.get(lang, {}).get(slug, default)


from names_competences import COMPETENCES


@register.simple_tag(takes_context=True)
def comp_label(context, libelle):
    """Libellé de compétence dans la langue du visiteur ; sinon le texte du catalogue."""
    lang = context.get("lang", "fr")
    return COMPETENCES.get(lang, {}).get(libelle, libelle)
