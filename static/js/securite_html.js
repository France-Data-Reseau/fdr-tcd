// Échappement HTML et contrôle des URL de la page de restitution.
// Fonctions PURES (aucun accès au DOM) : chargé AVANT restitution.js (voir
// templates/restitution.html) et testé sous Node (tests/js/). Toute valeur
// venant de Grist passe par esc() (texte) ou escAttr() (attribut entre
// guillemets) avant d'entrer dans un innerHTML ; une URL de lien ou d'image
// passe en plus par urlSure() (http(s) uniquement : ni javascript:, ni data:,
// ni vbscript:).
var SecuriteHtml = (function() {
    'use strict';

    /* Même résultat que la version d'origine (textContent puis innerHTML d'un
       <div>) : &, <, > et l'espace insécable (&nbsp;) sont échappés, PAS les
       guillemets ; null et undefined donnent une chaîne vide. */
    function esc(s) {
        if (s === null || s === undefined) return '';
        return String(s)
            .replace(/&/g, '&amp;')
            .replace(/ /g, '&nbsp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
    }

    /* Attribut HTML : esc() n'échappe pas les guillemets */
    function escAttr(s) { return esc(s).replace(/"/g, '&quot;'); }

    /* URL d'image ou de lien venant de Grist : http(s) uniquement */
    function urlSure(u) { return /^https?:\/\//i.test(u || '') ? u : ''; }

    return { esc: esc, escAttr: escAttr, urlSure: urlSure };
})();
