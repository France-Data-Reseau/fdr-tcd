"""Emoji d'un cas d'usage — source unique pour les formulaires ET la carte
(l'API de restitution transmet l'emoji de chaque cas d'usage au navigateur).

Ordre de priorité :
1. la colonne ``emoji`` de BDD_CasUsages, si elle est renseignée dans Grist
   (modifiable directement par l'équipe, sans déploiement) ;
2. la table de référence ci-dessous, par nom de cas d'usage (revue du
   2026-11-23 : un emoji distinct par cas, lisible à 14 px, Unicode ≤ 12) ;
3. l'emoji du thème du cas d'usage (cas d'usage créé depuis l'application) ;
4. 📋 par défaut.

L'ancienne règle « mot-clé contenu dans le nom » est abandonnée : elle donnait
💧 à tout nom contenant « niveau » ou « réseau », ♻️ aux feux « tricolores »…
"""

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from app.repositories.base import extract_values

EMOJI_PAR_DEFAUT = "📋"
_LONGUEUR_MAX = 16  # un emoji (même composé) — au-delà, saisie Grist ignorée

_DIACRITIQUES = re.compile("[̀-ͯ]")


def normaliser(texte: str | None) -> str:
    """Clé de comparaison : minuscules, sans accents, apostrophes droites,
    espaces simples (les noms Grist ont parfois des espaces en trop)."""
    texte = unicodedata.normalize("NFD", (texte or "").lower().replace("’", "'"))
    return " ".join(_DIACRITIQUES.sub("", texte).split())


# Emoji de référence par cas d'usage (clé : nom normalisé)
_REFERENCE: dict[str, str] = {
    normaliser(nom): emoji
    for nom, emoji in (
        # Gestion des bâtiments
        ("Suivi de la consommation et de la performance énergétique des bâtiments", "⚡"),
        ("Mesure de la qualité de l’air intérieur (température, humidité, CO2)", "🌡️"),
        ("Télérelève de la consommation multi-fluides (électricité, gaz, eau)", "📡"),
        ("Contrôle des installations et équipements techniques (GTB)", "⚙️"),
        ("Comptage entrées / sorties", "🚪"),
        ("Suivi de température des chambres froides", "🧊"),
        ("Surveillance de l'eau chaude sanitaire (ECS)", "🚿"),
        # Gestion de l'éclairage public
        ("Pilotage de l'éclairage public à l'armoire et/ou au point lumineux", "💡"),
        ("Pilotage de l'éclairage public à l'armoire", "🎛️"),
        # Gestion des déchets (🗑️ écarté : se lit « supprimer » dans une liste)
        ("Mesure du niveau de remplissage des poubelles et des PAV", "🚮"),
        ("Détection d'encombrants et de dépôts sauvages", "🛋️"),
        ("Optimisation des opérations de collecte", "🚛"),
        ("Evaluation de la propreté de l'espace public", "🧹"),
        # Gestion de l'eau
        ("Pilotage de l'arrosage des espaces verts (parcs et jardins, stades)", "🌷"),
        ("Télérelève des compteurs individuels", "🚰"),
        ("Télérelève des compteurs de sectorisation", "🏘️"),
        ("Détection de fuites sur le réseau de canalisations", "💧"),
        ("Surveillance des avaloirs du réseau d'assainissement", "🌧️"),
        # Gestion des risques environnementaux
        ("Surveillance du niveau des cours d'eau et des crues", "🌊"),
        ("Détection des îlots de chaleur / fraîcheur", "☀️"),
        ("Mesure du niveau de bruit et des nuisances sonores", "🔊"),
        ("Mesure de la qualité de l’air extérieur et détection d'allergènes", "🌬️"),
        ("Détection des départs de feux de forêt", "🔥"),
        ("Mesure de la qualité des eaux de rivière et détection de polluants", "🧪"),
        ("Détection de l'apparition de verglas sur le réseau routier", "❄️"),
        ("Surveillance des points d'eau incendie", "🚒"),
        ("Suivi de l'évolution du trait de côte", "🏖️"),
        ("Suivi du risque de submersion marine", "🌀"),
        # Gestion des mobilités
        ("Comptage des mobilités douces et analyse des flux", "🚲"),
        ("Gestion des places de parking et du stationnement", "🅿️"),
        ("Pilotage de la signalisation routière et des feux tricolores", "🚦"),
        ("Suivi des bornes de recharge pour véhicules électriques", "🔌"),
        ("Suivi, analyse et régulation du trafic et des transports", "🚗"),
        ("Diagnostic et gestion de la voirie", "🛣️"),
        # Gestion du patrimoine culturel
        ("Conservation des oeuvres", "🖼️"),
        ("Valorisation du patrimoine culturel", "🏰"),
        # Gestion de la sécurité et de la sûreté publique
        ("Contrôle d'accès aux bâtiments et équipements publics", "🔐"),
        ("Vidéoprotection et détection d'événements dans l'espace public", "📹"),
        # Gestion de la relation citoyenne
        ("Signalement d'anomalies dans l'espace public", "📲"),
        ("Information et échanges avec les services publics locaux", "💬"),
        ("Consultation publique et concertation citoyenne", "🙋"),
        ("Mesure de fréquentation et comptage de visiteurs", "👥"),
        # Sans thème
        ("Suivi du taux d'humidité des sols (recherche)", "🌱"),
        ("Suivi de la demande en eau des arbres (optimisation de l'arrosage)", "🌳"),
        ("Comptage du nombre d'ouverture des portes de bus "
         "(optimisation de la maintenance)", "🚌"),
        ("Suivi météo (stations météo)", "⛅"),
    )
}

# Repli par thème (cas d'usage sans emoji propre, ex. créé depuis l'application)
_PAR_THEME: dict[str, str] = {
    normaliser(theme): emoji
    for theme, emoji in (
        ("Gestion de l'eau", "💧"),
        ("Gestion de l'éclairage public", "🔆"),
        ("Gestion de la relation citoyenne", "🤝"),
        ("Gestion de la sécurité et de la sûreté publique", "🛡️"),
        ("Gestion des bâtiments", "🏢"),
        ("Gestion des déchets", "♻️"),
        ("Gestion des mobilités", "🚊"),
        ("Gestion des risques environnementaux", "🌍"),
        ("Gestion du patrimoine culturel", "🏛️"),
    )
}


_INTERDITS = re.compile(r"[<>&\"'A-Za-z\s]")


def _saisie_valide(saisi: str) -> bool:
    """Saisie Grist acceptée : courte, sans lettre ni balise (un emoji, pas un
    mot ni du HTML — la carte l'insère dans la page). Sinon : référence."""
    return bool(saisi) and len(saisi) <= _LONGUEUR_MAX and not _INTERDITS.search(saisi)


def emoji_reference(nom: str | None) -> str | None:
    """Emoji de la table de référence pour ce nom de cas d'usage (ou None)."""
    return _REFERENCE.get(normaliser(nom))


def emoji_cas_usage(cas: Mapping[str, Any] | None) -> str:
    """Emoji d'un cas d'usage (record BDD_CasUsages) — voir l'ordre en tête."""
    if not cas:
        return EMOJI_PAR_DEFAUT
    saisi = str(cas.get("emoji") or "").strip()
    if _saisie_valide(saisi):
        return saisi
    reference = emoji_reference(str(cas.get("nom") or ""))
    if reference:
        return reference
    for theme in extract_values(cas.get("theme")):
        par_theme = _PAR_THEME.get(normaliser(theme))
        if par_theme:
            return par_theme
    return EMOJI_PAR_DEFAUT
