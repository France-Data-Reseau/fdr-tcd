// Filtres de la page de restitution : fonctions PURES (aucun accès au DOM),
// chargées AVANT restitution.js (voir templates/restitution.html) et testées
// sous Node (tests/js/). restitution.js lit les champs du formulaire puis
// délègue ici le calcul.
var FiltresRestitution = (function() {
    'use strict';

    /* Filtre en cascade : un cas d'usage reste proposé si aucun thème n'est
       choisi, ou s'il relève du thème choisi. */
    function casVisible(nomCas, theme, themesParCas) {
        return !theme || ((themesParCas || {})[nomCas] || []).indexOf(theme) !== -1;
    }

    /* Le projet passe-t-il les filtres de projet (thème, connectivité,
       avancement, cas d'usage cochés) ? */
    function projetRetenu(p, f) {
        if (f.domaine && p.domaine.indexOf(f.domaine) === -1) return false;
        if (f.connectivite && p.connectivite.indexOf(f.connectivite) === -1) return false;
        if (f.avancement && p.avancement !== f.avancement) return false;
        if (f.cas.length) {
            var ok = p.cas_usages.some(function(cu) {
                var nom = typeof cu === 'object' ? cu.nom : cu;
                return f.cas.indexOf(nom) !== -1;
            });
            if (!ok) return false;
        }
        return true;
    }

    /* Collectivités retenues par les filtres, chacune avec ses seuls projets
       retenus. criteres : { couverture, statut, domaine, connectivite,
       avancement, cas: [noms cochés] } (valeur vide = filtre inactif).
       Dès qu'un filtre de projet est actif, une collectivité sans projet
       retenu disparaît ; sinon toutes les collectivités du type choisi
       restent, même sans projet. */
    function filtrerCollectivites(collectivites, criteres) {
        var f = {
            couverture: criteres.couverture || '',
            statut: criteres.statut || '',
            domaine: criteres.domaine || '',
            connectivite: criteres.connectivite || '',
            avancement: criteres.avancement || '',
            cas: criteres.cas || []
        };
        var filtreProjet = !!(f.domaine || f.connectivite || f.avancement || f.cas.length);
        var filtered = [];
        collectivites.forEach(function(c) {
            if (f.couverture && c.couverture !== f.couverture) return;
            if (f.statut && c.statut !== f.statut) return;

            var projets = c.projets;
            if (filtreProjet) {
                projets = projets.filter(function(p) { return projetRetenu(p, f); });
                if (projets.length === 0) return;
            }

            filtered.push({
                id: c.id, nom: c.nom, statut: c.statut, couverture: c.couverture,
                dep: c.dep, reg: c.reg, lat: c.lat, lng: c.lng,
                adresse: c.adresse, siren: c.siren, site_web: c.site_web,
                nb_projets: projets.length, projets: projets
            });
        });
        return filtered;
    }

    return {
        casVisible: casVisible,
        projetRetenu: projetRetenu,
        filtrerCollectivites: filtrerCollectivites
    };
})();
