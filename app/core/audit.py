"""Journal d'audit applicatif (logger « audit »).

Événements tracés, une ligne chacun, au format ``ÉVÉNEMENT clé=valeur …`` :

- ``LOGIN_OK`` / ``LOGIN_ECHEC`` : empreinte de l'email, IP, mode (``oidc``,
  seul mode de connexion), motif ;
- ``LOGOUT`` : empreinte de l'email, IP ;
- ``SESSION_EXPIREE`` : empreinte de l'email, motif (durée absolue dépassée,
  session révoquée par une déconnexion, session sans identifiant) ;
- ``DROITS_MODIFIES`` : id du compte, droits avant -> après, id de
  l'administrateur ;
- ``AUDIT_ECRITURE`` : chaque requête d'écriture (méthode, chemin sans
  query, statut, id de l'utilisateur ou « anonyme ») — posée par
  ``JournalAuditMiddleware`` (app/core/middlewares.py).

Règles :

- JAMAIS d'email en clair, dans AUCUN journal de l'application (audit ou
  non) : on journalise l'id du compte, ou à défaut une empreinte de l'email
  (HMAC-SHA256 À CLÉ de l'email en minuscules, tronqué à 16 caractères
  hexadécimaux). Sans la clé (``AUDIT_CLE_EMPREINTE``, ou dérivée de
  ``SECRET_KEY``), l'empreinte ne se recalcule pas : qui détient seulement les
  journaux ne peut pas confirmer qu'un email donné y figure. Pour retrouver
  les lignes d'un compte, calculer son empreinte DANS le conteneur :
  ``python -c "from app.core.audit import empreinte_email;
  print(empreinte_email('prenom.nom@exemple.fr'))"``. Les journaux restent des
  données personnelles pseudonymisées (IP, id des comptes) : durée de
  conservation et accès restreint s'appliquent ;
- JAMAIS de secret (jeton, code d'autorisation, cookie, clé) ;
- les valeurs sont nettoyées (pas de retour à la ligne : pas d'injection de
  fausses lignes dans le journal).
"""

import hashlib
import hmac
import logging
import re

audit_logger = logging.getLogger("audit")

_LONGUEUR_EMPREINTE = 16
_CARACTERES_INTERDITS = re.compile(r"[\x00-\x1f\x7f\"]")


def _cle_empreinte() -> bytes:
    # Import tardif : app.dependencies importe ce module
    from app.dependencies import get_settings

    return get_settings().cle_empreinte_audit


def empreinte_email(email: str | None) -> str:
    """Empreinte courte et stable d'un email (HMAC-SHA256 à clé de l'email
    en minuscules) — ne se recalcule pas sans la clé."""
    normalise = (email or "").strip().lower()
    if not normalise:
        return "-"
    return hmac.new(
        _cle_empreinte(), normalise.encode("utf-8", "surrogatepass"), hashlib.sha256
    ).hexdigest()[:_LONGUEUR_EMPREINTE]


def _formater(valeur: object) -> str:
    texte = _CARACTERES_INTERDITS.sub("", str(valeur))[:200]
    if not texte:
        return "-"
    return f'"{texte}"' if " " in texte else texte


def journaliser(evenement: str, **champs: object) -> None:
    """Écrit un événement d'audit (niveau INFO, logger « audit »)."""
    details = " ".join(f"{cle}={_formater(valeur)}" for cle, valeur in champs.items())
    audit_logger.info("%s %s", evenement, details)
