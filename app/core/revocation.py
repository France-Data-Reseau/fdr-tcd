"""Registre des sessions révoquées (déconnexion).

Les cookies de session sont signés et sans état côté serveur : sans registre,
une COPIE du cookie restait valide jusqu'à la durée absolue (12 h) après la
déconnexion. ``open_user_session`` pose un identifiant aléatoire (``sid``) ;
POST /logout l'inscrit ici, et ``dependencies._session_encore_valide`` refuse
toute session dont le ``sid`` est révoqué.

- Une entrée = ``sid`` → instant (horloge murale) où la session aurait de
  toute façon expiré (``auth_at`` + durée absolue) : au-delà, elle est purgée.
- Le registre vit EN MÉMOIRE (consulté à chaque requête, sans E/S) et est
  recopié dans un fichier JSON sous ``/app/data`` (volume) à chaque
  révocation : une révocation survit à un redémarrage. Écriture atomique
  (fichier temporaire puis remplacement).
- Invariant MONO-WORKER (comme le cache, les compteurs de connexion et
  slowapi) : un second process ne verrait pas les révocations du premier
  avant son propre redémarrage.
- Un fichier impossible à écrire (système de fichiers en lecture seule, sans
  volume sur ``/app/data``) n'empêche jamais la déconnexion : la révocation
  reste en mémoire jusqu'au prochain redémarrage (un seul WARNING par
  processus). Chemin vide : registre en mémoire seule.
- Fichier ILLISIBLE au chargement (tronqué, corrompu, pas un objet JSON) :
  les révocations qu'il portait sont perdues. Échec FERMÉ : toute session
  authentifiée avant la création du registre (démarrage du processus, le
  registre est chargé dans le lifespan) est refusée
  (``anterieure_a_une_perte``) — reconnexion de tous, silencieuse si la
  session SSO de l'IdP est encore ouverte. Le fichier est mis de côté
  (``<nom>.illisible-<horodatage>``) pour analyse, jamais écrasé ; s'il ne
  peut pas être renommé (ni même consulté : dossier non traversable, volume
  en erreur), il est laissé en place et les révocations restent en mémoire.
  Une ERROR est journalisée au chargement. Un fichier ABSENT
  (premier démarrage) n'est pas une perte.
- La perte est NOTÉE à côté du registre (``<nom>.perte`` : instant à partir
  duquel les sessions sont acceptées) AVANT la mise de côté : les
  redémarrages suivants, qui trouvent le fichier d'origine absent ou réécrit
  avec les seules nouvelles révocations, continuent de refuser les sessions
  antérieures à la perte, jusqu'à ce que la durée absolue d'une session les
  ait de toute façon expirées (la note est alors supprimée). Si la note ne
  peut pas être écrite, le fichier illisible reste en place : c'est lui qui
  porte la perte au redémarrage suivant. Note illisible : échec fermé depuis
  le démarrage en cours (ERROR), puis note réécrite.
"""

import json
import logging
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

# Garde-fou mémoire : au-delà, les révocations les plus proches de leur
# expiration naturelle sont oubliées les premières
MAX_REVOCATIONS = 50_000
_LONGUEUR_MAX_SID = 64
# Durée absolue d'une session par défaut (SESSION_ABSOLUTE_MAX_AGE_SECONDS) :
# au-delà, une perte notée ne peut plus concerner aucune session valide
DUREE_SESSION_MAX = 12 * 3600


class RegistreRevocations:
    def __init__(
        self,
        fichier: str | Path,
        horloge: Callable[[], float] = time.time,
        max_entrees: int = MAX_REVOCATIONS,
        duree_session_max: float = DUREE_SESSION_MAX,
    ):
        # Chemin vide : mémoire seule (aucune lecture ni écriture de fichier)
        self._fichier = Path(fichier) if str(fichier).strip() else None
        # Note de perte, à côté du registre (voir la docstring du module)
        self._note = (
            self._fichier.with_name(self._fichier.name + ".perte")
            if self._fichier else None
        )
        self._horloge = horloge
        self._max = max_entrees
        self._duree_session = duree_session_max
        self._verrou = threading.Lock()
        self._revoques: dict[str, float] | None = None  # chargé au premier usage
        self._echec_ecriture_signale = False
        # Seconde (horloge murale) de création du registre : les sessions
        # authentifiées avant elle ont pu être révoquées par un processus
        # précédent. Arrondi inférieur : une session ouverte dans la même
        # seconde, après le démarrage, reste acceptée.
        self._debut = math.floor(horloge())
        # Perte constatée (ce démarrage) ou notée (démarrage précédent) : les
        # sessions authentifiées avant ce seuil sont refusées ; fichier jamais
        # réécrit s'il n'a pas pu être mis de côté
        self._seuil_perte: float | None = None
        self._ecriture_interdite = False

    # --- Interne (sous verrou) ---

    def _lire(self) -> dict[str, object]:
        """Contenu du fichier ; ValueError s'il n'est pas un objet JSON.

        FileNotFoundError si aucun fichier ordinaire n'existe à ce chemin
        (absent, dossier parent qui est un fichier, dossier) : aucune
        révocation n'a pu y être écrite, rien n'est perdu ; l'écriture
        échouera ensuite (WARNING, révocations en mémoire seule)."""
        if self._fichier is None or not self._fichier.is_file():
            raise FileNotFoundError
        donnees = json.loads(self._fichier.read_text(encoding="utf-8"))
        if not isinstance(donnees, dict):
            raise ValueError("objet JSON attendu")
        return donnees

    def _lire_note(self) -> float | None:
        """Instant de la perte notée par un démarrage précédent ; None sans
        note, ou si la durée absolue d'une session s'est écoulée depuis (note
        alors supprimée). OSError ou ValueError si la note est illisible."""
        if self._note is None or not self._note.is_file():
            return None
        seuil = json.loads(self._note.read_text(encoding="utf-8"))
        if (
            isinstance(seuil, bool) or not isinstance(seuil, int | float)
            or not math.isfinite(seuil)
        ):
            raise ValueError("instant attendu")
        if seuil + self._duree_session <= self._horloge():
            try:
                self._note.unlink(missing_ok=True)
            except OSError:
                pass  # périmée de toute façon : ignorée au prochain chargement
            return None
        return float(seuil)

    def _noter_perte(self) -> bool:
        """Note la perte (début de ce registre) pour les redémarrages
        suivants ; faux si la note n'a pas pu être écrite."""
        if self._note is None:
            return False
        try:
            self._remplacer(self._note, self._debut)
        except OSError:
            return False
        return True

    @staticmethod
    def _remplacer(cible: Path, contenu: object) -> None:
        """Écrit ``contenu`` (JSON) dans ``cible`` de façon atomique (fichier
        temporaire du même dossier, puis remplacement) ; OSError sinon."""
        cible.parent.mkdir(parents=True, exist_ok=True)
        descripteur, temporaire = tempfile.mkstemp(
            dir=cible.parent, prefix=".revocations-", suffix=".json"
        )
        try:
            with os.fdopen(descripteur, "w", encoding="utf-8") as flux:
                json.dump(contenu, flux)
            os.chmod(temporaire, 0o600)
            os.replace(temporaire, cible)
        except BaseException:
            Path(temporaire).unlink(missing_ok=True)
            raise

    def _mettre_de_cote(self, fichier: Path) -> str:
        """Renomme le fichier illisible (jamais écrasé) ; nom retenu, ou
        chaîne vide s'il a dû rester en place (écriture alors interdite).

        Jamais d'exception : ``Path.exists`` relance toute erreur de ``stat``
        autre que « absent » (EACCES d'un dossier non traversable, erreur
        d'un volume réseau), qui sortirait sinon de ``_charger`` avant que le
        registre ne soit en place — chaque requête authentifiée, déconnexion
        comprise, échouerait alors."""
        horodatage = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self._horloge()))
        for rang in range(100):
            suffixe = f".illisible-{horodatage}" + (f"-{rang}" if rang else "")
            cible = fichier.with_name(fichier.name + suffixe)
            try:
                if cible.exists():
                    continue
                fichier.rename(cible)
            except OSError:
                break
            return cible.name
        self._ecriture_interdite = True
        return ""

    def _charger(self) -> dict[str, float]:
        if self._revoques is not None:
            return self._revoques
        revoques: dict[str, float] = {}
        donnees: dict[str, object] = {}
        note_illisible = ""
        try:
            seuil = self._lire_note()
        except (OSError, ValueError) as exc:  # échec fermé depuis ce démarrage
            seuil, note_illisible = self._debut, type(exc).__name__
        if seuil is not None:
            # Jamais au-delà de ce démarrage (horloge revenue en arrière) :
            # une session ouverte depuis est toujours acceptée
            seuil = min(seuil, self._debut)
        registre_illisible = False
        try:
            donnees = self._lire()
        except FileNotFoundError:
            pass  # premier démarrage, ou mémoire seule : rien n'est perdu
        except (OSError, ValueError) as exc:  # UnicodeDecodeError compris
            seuil, registre_illisible = self._debut, True
            # Perte notée AVANT la mise de côté : sans note, le fichier
            # illisible reste en place pour porter la perte au redémarrage
            mis_de_cote = ""
            if self._fichier is not None and self._noter_perte():
                mis_de_cote = self._mettre_de_cote(self._fichier)
            else:
                self._ecriture_interdite = True
            logger.error(
                "Registre des sessions révoquées illisible (%s) : %s ; sessions "
                "ouvertes avant le démarrage refusées (reconnexion de tous)",
                type(exc).__name__,
                f"fichier mis de côté sous {mis_de_cote}" if mis_de_cote
                else "fichier laissé en place, révocations gardées en mémoire",
            )
        if registre_illisible:
            pass  # perte de ce démarrage déjà notée et signalée
        elif note_illisible:
            self._noter_perte()
            logger.error(
                "Note de perte du registre des sessions révoquées illisible "
                "(%s) : sessions ouvertes avant le démarrage refusées "
                "(reconnexion de tous)", note_illisible,
            )
        elif seuil is not None:
            logger.warning(
                "Registre des sessions révoquées perdu lors d'un démarrage "
                "précédent (%s UTC) : sessions ouvertes avant cet instant "
                "refusées",
                time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(seuil)),
            )
        self._seuil_perte = seuil
        for sid, expire in donnees.items():
            if (
                isinstance(sid, str) and 0 < len(sid) <= _LONGUEUR_MAX_SID
                and isinstance(expire, int | float) and not isinstance(expire, bool)
            ):
                revoques[sid] = float(expire)
        self._revoques = revoques
        self._purger(revoques)
        return revoques

    def _purger(self, revoques: dict[str, float]) -> None:
        maintenant = self._horloge()
        for sid in [s for s, expire in revoques.items() if expire <= maintenant]:
            del revoques[sid]
        if len(revoques) > self._max:
            for sid, _ in sorted(revoques.items(), key=lambda e: e[1])[
                : len(revoques) - self._max
            ]:
                del revoques[sid]

    def _ecrire(self, revoques: dict[str, float]) -> None:
        if self._fichier is None or self._ecriture_interdite:
            return
        try:
            self._remplacer(self._fichier, revoques)
        except OSError as exc:
            # Révocation conservée en mémoire jusqu'au prochain redémarrage ;
            # signalé une fois par processus (pas une ligne par déconnexion)
            if not self._echec_ecriture_signale:
                self._echec_ecriture_signale = True
                logger.warning(
                    "Registre des sessions révoquées non écrit (%s) — révocations "
                    "gardées en mémoire jusqu'au prochain redémarrage",
                    type(exc).__name__,
                )

    # --- API ---

    def charger(self) -> None:
        """Lit le fichier maintenant (au démarrage) : un fichier illisible est
        signalé tout de suite, pas à la première requête qui porte une
        session. Sans effet s'il est déjà chargé."""
        with self._verrou:
            self._charger()

    def anterieure_a_une_perte(self, auth_at: float | None) -> bool:
        """Vrai si une perte du registre a été constatée au chargement, ou
        notée par un démarrage précédent, et que la session a été
        authentifiée avant elle (ou sans instant connu) : elle a pu être
        révoquée, elle est refusée (échec fermé)."""
        with self._verrou:
            self._charger()
            seuil = self._seuil_perte
        if seuil is None:
            return False
        return auth_at is None or auth_at < seuil

    def revoquer(self, sid: str | None, expire_a: float) -> None:
        """Révoque la session ``sid`` jusqu'à ``expire_a`` (horloge murale)."""
        if not sid or len(sid) > _LONGUEUR_MAX_SID:
            return
        with self._verrou:
            revoques = self._charger()
            if expire_a <= self._horloge():
                return  # déjà expirée d'elle-même
            revoques[sid] = float(expire_a)
            self._purger(revoques)
            self._ecrire(revoques)

    def est_revoquee(self, sid: str | None) -> bool:
        if not sid:
            return False
        with self._verrou:
            expire = self._charger().get(sid)
            return expire is not None and expire > self._horloge()

    def nombre(self) -> int:
        with self._verrou:
            return len(self._charger())
