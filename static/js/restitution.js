// Page de restitution (externalisé de restitution.html v1 — comportement
// identique). Seule adaptation : USER est lu depuis les data-attributes de
// #main-content (plus d'interpolation Jinja dans le JS — CSP stricte).
// Fonctions pures dans des modules chargés AVANT celui-ci (testés sous Node,
// tests/js/) : échappement et URL sûres (securite_html.js), filtres
// (filtres_restitution.js).
(function() {
    /* ---------- Échappement (securite_html.js) ----------
       esc() : texte ; escAttr() : attribut entre guillemets ; urlSure() :
       URL http(s) uniquement (lien ou image venant de Grist). */
    var esc = SecuriteHtml.esc;
    var escAttr = SecuriteHtml.escAttr;
    var urlSure = SecuriteHtml.urlSure;

    /* ---------- Palette ---------- */
    var PIE_COLORS = ['#43bfb5','#bed630','#339e95','#e8a838','#5b8def','#e06070','#9dd8d3','#a8bf2a','#7a6fbe','#f0b86e','#64747d','#c5ccd1'];
    var AVANCEMENT_COLORS = {
        'En réflexion':'#e8a838','Réflexion':'#e8a838',
        'En cours':'#43bfb5','En cours de déploiement':'#43bfb5','Déploiement':'#43bfb5',
        'Opérationnel':'#bed630','Terminé':'#bed630',
        'Abandonné':'#c5ccd1','Suspendu':'#c5ccd1'
    };

    /* ---------- Emojis cas d'usage ----------
       Fournis par l'API (source unique : app/core/emojis.py — emoji saisi dans
       Grist, sinon table de référence, sinon emoji du thème). Renvoie du HTML
       ÉCHAPPÉ : la valeur vient d'une cellule Grist modifiable. */
    function getCasEmoji(cu) {
        var table = (allData && allData.filtres.cas_usages_emojis) || {};
        var nom = (cu && typeof cu === 'object') ? cu.nom : cu;
        var emoji = (cu && typeof cu === 'object' && cu.emoji) ? cu.emoji : (table[nom] || '📋');
        return esc(String(emoji));
    }

    /* ---------- State ---------- */
    var mainContent = document.getElementById('main-content');
    var USER = {
        droits: mainContent.dataset.droits || '',
        collectivite_id: parseInt(mainContent.dataset.collectiviteId || '0', 10) || 0
    };
    var allData = null, map = null, markersLayer = null;
    var statutColors = {};
    var collMiniMap = null;
    var avancementSteps = [''];
    var FILTER_IDS = ['f-couverture','f-statut','f-domaine','f-connectivite'];

    /* ---------- Onglets ----------
       Rôles ARIA tablist/tab (annoncés aux lecteurs d'écran). Navigation
       clavier identique à la version déployée : les deux onglets restent dans
       l'ordre de tabulation (pas de tabindex itinérant, non approuvé — voir
       ECARTS_UX_V1_V2 §2). */
    var onglets = Array.prototype.slice.call(document.querySelectorAll('.tab-btn'));
    function activerOnglet(btn) {
        onglets.forEach(function(b) {
            b.classList.remove('active');
            b.setAttribute('aria-selected', 'false');
        });
        document.querySelectorAll('.tab-content').forEach(function(c) { c.classList.remove('active'); });
        btn.classList.add('active');
        btn.setAttribute('aria-selected', 'true');
        document.getElementById('tab-' + btn.dataset.tab).classList.add('active');
        if (btn.dataset.tab === 'general' && map) setTimeout(function() { map.invalidateSize(); }, 100);
        if (btn.dataset.tab === 'ma-collectivite' && allData) initMaCollectivite();
    }
    onglets.forEach(function(btn) {
        btn.addEventListener('click', function() { activerOnglet(btn); });
    });

    /* ---------- Carte ---------- */
    /* Serveur de tuiles OpenStreetMap (sans sous-domaines a/b/c, dépréciés) */
    var TUILES_OSM = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
    var TARGET_SCALE = 32000000;      // échelle cartographique cible : 1:32 000 000
    var FRANCE_CENTER = [46.7, 2.4];
    // Zoom Web Mercator donnant l'échelle voulue à une latitude donnée (96 dpi)
    function zoomForScale(scale, lat) {
        var resVoulue = scale * 0.00026458333; // m/px (1 px = 0.264583 mm à 96 dpi)
        var resZoom0 = 156543.03392 * Math.cos(lat * Math.PI / 180);
        return Math.log2(resZoom0 / resVoulue);
    }
    function applyFranceScale() {
        map.setView(FRANCE_CENTER, zoomForScale(TARGET_SCALE, FRANCE_CENTER[0]), { animate: false });
    }
    function initMap() {
        // zoomSnap:0 → autorise un zoom fractionnaire (échelle précise)
        map = L.map('map', { zoomSnap: 0, zoomDelta: 0.5 });
        L.tileLayer(TUILES_OSM, {
            attribution: '&copy; OpenStreetMap', maxZoom: 18
        }).addTo(map);
        L.control.scale({ metric: true, imperial: false, maxWidth: 150 }).addTo(map);
        markersLayer = L.layerGroup().addTo(map);
        /* Chaque marqueur porte son nombre de projets : rayon recalculé au zoom */
        map.on('zoomend', function() {
            markersLayer.eachLayer(function(l) {
                if (l.nbProjets) l.setRadius(rayonMarqueur(l.nbProjets));
            });
        });
        applyFranceScale();
    }

    /* ---------- Chargement ----------
       Le statut HTTP est vérifié AVANT de lire le corps. En cas d'erreur, un
       message adapté s'affiche (lien de reconnexion si la session a expiré,
       bouton « Réessayer » sinon) et allData reste null : les filtres n'ont
       alors rien à recalculer. */
    var MESSAGES_CHARGEMENT = {
        401: 'Votre session a expiré. Reconnectez-vous pour afficher la cartographie.',
        429: 'Trop de requêtes en peu de temps. Réessayez dans une minute.',
        defaut: 'Le service est momentanément indisponible. Réessayez dans quelques instants.'
    };
    var overlayChargement = document.getElementById('loading-overlay');
    var contenuChargement = overlayChargement.innerHTML;

    /* « Réessayer » détruit le bouton qui avait le focus : après un nouvel
       essai lancé par ce bouton, le focus est rendu à l'élément utile
       (nouveau bouton, lien de reconnexion, ou onglet actif) — seulement s'il
       a été perdu, pour ne jamais le voler à qui a tabulé ailleurs. */
    function rendreLeFocus(element) {
        var actif = document.activeElement;
        if (element && (!actif || actif === document.body)) element.focus();
    }

    function afficherErreurChargement(statut, relance) {
        var h = '<div class="card carte-erreur" role="alert">' +
            '<p class="carte-erreur-texte">' + esc(MESSAGES_CHARGEMENT[statut] || MESSAGES_CHARGEMENT.defaut) + '</p>' +
            '<div class="btn-group">';
        if (statut === 401) {
            h += '<a href="/login" class="btn btn-primary">Se reconnecter</a>';
        } else {
            h += '<button type="button" class="btn btn-primary" id="carte-reessayer">Réessayer</button>';
        }
        h += '</div></div>';
        mainContent.style.display = 'none';
        overlayChargement.innerHTML = h;
        overlayChargement.style.display = '';
        var bouton = document.getElementById('carte-reessayer');
        if (bouton) bouton.addEventListener('click', function() { loadData(true); });
        if (relance) rendreLeFocus(overlayChargement.querySelector('.btn'));
    }

    function donneesValides(d) {
        return !!(d && d.filtres && Array.isArray(d.collectivites));
    }

    /* relance : chargement relancé par le bouton « Réessayer » (jamais au
       premier chargement : la page ne prend pas le focus d'elle-même) */
    async function loadData(relance) {
        overlayChargement.innerHTML = contenuChargement;
        overlayChargement.style.display = '';
        var donnees = null, statut = 0;
        try {
            var resp = await fetch('/api/cartographie/donnees', { headers: { 'Accept': 'application/json' } });
            statut = resp.status;
            if (resp.ok) donnees = await resp.json();
        } catch(e) {
            donnees = null;  /* réseau injoignable ou corps illisible */
        }
        if (!donneesValides(donnees)) {
            /* 200 au corps inattendu : message générique */
            afficherErreurChargement(statut === 200 ? 0 : statut, relance);
            return;
        }
        try {
            allData = donnees;
            overlayChargement.style.display = 'none';
            mainContent.style.display = '';
            statutColors = {};
            (allData.filtres.statuts || []).forEach(function(s, i) {
                statutColors[s] = PIE_COLORS[i % PIE_COLORS.length];
            });
            initFilters();
            applyFilters();
            setTimeout(function() { map.invalidateSize(); }, 150);
            /* Contenu visible : il peut recevoir le focus */
            if (relance) rendreLeFocus(document.querySelector('.tab-btn.active'));
        } catch(e) {
            allData = null;
            afficherErreurChargement(0, relance);
        }
    }

    /* ---------- Filtres ---------- */
    function initFilters() {
        var f = allData.filtres;
        populateSelect('f-couverture', f.couvertures);
        populateSelect('f-statut', f.statuts);
        populateSelect('f-domaine', f.domaines);
        populateSelect('f-connectivite', f.connectivites);

        /* Slider avancement */
        avancementSteps = [''].concat(f.avancements || []);
        var slider = document.getElementById('av-slider');
        slider.max = avancementSteps.length - 1;
        slider.value = 0;
        updateSliderLabel();
        slider.addEventListener('input', function() {
            updateSliderLabel();
            applyFilters();
        });

        /* Cas d'usage checkboxes */
        var checks = document.getElementById('cas-usage-checks');
        var casUsages = f.cas_usages || [];
        checks.innerHTML = '';
        casUsages.forEach(function(cu) {
            var lbl = document.createElement('label');
            lbl.className = 'cas-check-item';
            lbl.innerHTML = '<input type="checkbox" value="' + escAttr(cu) + '"><span class="cas-emoji">' + getCasEmoji(cu) + '</span><span>' + esc(cu) + '</span>';
            lbl.querySelector('input').addEventListener('change', applyFilters);
            checks.appendChild(lbl);
        });
    }

    function updateSliderLabel() {
        var slider = document.getElementById('av-slider');
        var label = document.getElementById('av-slider-label');
        var idx = parseInt(slider.value);
        label.textContent = avancementSteps[idx] || 'Tous';
        slider.setAttribute('aria-valuetext', label.textContent);
        var color = AVANCEMENT_COLORS[avancementSteps[idx]] || 'var(--gray-500)';
        label.style.color = idx > 0 ? color : '';
        label.style.fontWeight = idx > 0 ? '700' : '';
    }

    function populateSelect(id, values) {
        var sel = document.getElementById(id);
        var cur = sel.value;
        while (sel.options.length > 1) sel.remove(1);
        values.forEach(function(v) {
            var opt = document.createElement('option');
            opt.value = v; opt.textContent = v;
            sel.appendChild(opt);
        });
        sel.value = cur;
    }

    FILTER_IDS.forEach(function(id) {
        document.getElementById(id).addEventListener('change', applyFilters);
    });

    document.getElementById('reset-filters').addEventListener('click', function() {
        FILTER_IDS.forEach(function(id) { document.getElementById(id).value = ''; });
        document.getElementById('av-slider').value = 0;
        updateSliderLabel();
        document.querySelectorAll('#cas-usage-checks input').forEach(function(cb) { cb.checked = false; });
        applyFilters();
    });

    /* Filtre en cascade : le thème choisi restreint la liste des cas d'usage
       (les cas masqués sont aussi décochés pour ne pas filtrer en silence) */
    function syncCasUsageChecks() {
        var theme = document.getElementById('f-domaine').value;
        var themesParCas = (allData && allData.filtres.cas_usages_themes) || {};
        document.querySelectorAll('#cas-usage-checks .cas-check-item').forEach(function(lbl) {
            var cb = lbl.querySelector('input');
            var visible = FiltresRestitution.casVisible(cb.value, theme, themesParCas);
            lbl.style.display = visible ? '' : 'none';
            if (!visible) cb.checked = false;
        });
    }

    function applyFilters() {
        if (!allData) return;
        syncCasUsageChecks();
        var fCouv = document.getElementById('f-couverture').value;
        var fStat = document.getElementById('f-statut').value;
        var fDom  = document.getElementById('f-domaine').value;
        var fConn = document.getElementById('f-connectivite').value;
        var fAv   = avancementSteps[parseInt(document.getElementById('av-slider').value)] || '';
        var checkedCas = [];
        document.querySelectorAll('#cas-usage-checks input:checked').forEach(function(cb) {
            checkedCas.push(cb.value);
        });

        var filtered = FiltresRestitution.filtrerCollectivites(allData.collectivites, {
            couverture: fCouv, statut: fStat, domaine: fDom, connectivite: fConn,
            avancement: fAv, cas: checkedCas
        });

        updateStats(filtered);
        updateMap(filtered);
        updateCharts(filtered);
        updateProjetsList(filtered);
    }

    /* ---------- Filtrer par collectivité (clic carte) ---------- */
    function filterByCollectivite(collName) {
        FILTER_IDS.forEach(function(id) { document.getElementById(id).value = ''; });
        document.getElementById('av-slider').value = 0;
        updateSliderLabel();
        document.querySelectorAll('#cas-usage-checks input').forEach(function(cb) { cb.checked = false; });

        if (!allData) return;
        syncCasUsageChecks();
        var filtered = allData.collectivites.filter(function(c) { return c.nom === collName; });
        filtered = filtered.map(function(c) {
            return {
                id: c.id, nom: c.nom, statut: c.statut, couverture: c.couverture,
                dep: c.dep, reg: c.reg, lat: c.lat, lng: c.lng,
                adresse: c.adresse, siren: c.siren, site_web: c.site_web,
                url_logo: c.url_logo,
                nb_projets: c.projets.length, projets: c.projets
            };
        });
        updateStats(filtered);
        updateCharts(filtered);
        updateProjetsList(filtered);

        var card = document.getElementById('projets-list-card');
        if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    /* ---------- Modale projet ---------- */
    function openProjetModal(projetId, retourCollIds, collOrigineId) {
        if (!allData) return;
        var projet = null, coll = null;
        allData.collectivites.forEach(function(c) {
            c.projets.forEach(function(p) {
                if (p.id !== projetId) return;
                /* Projet porté par plusieurs collectivités : celle d'où l'on vient */
                if (!projet || c.id === collOrigineId) { projet = p; coll = c; }
            });
        });
        if (!projet) return;

        var h = '';
        /* Retour à l'aperçu de la collectivité (ouvert depuis la carte) */
        if (retourCollIds && retourCollIds.length) {
            h += '<button type="button" class="modal-retour" id="modal-retour">‹ Retour à ' +
                (retourCollIds.length > 1 ? 'la liste des collectivités' : esc(coll.nom)) + '</button>';
        }
        /* En-tête : l'avancement passe sous le titre (plus de badge contre la croix) */
        h += '<div class="modal-header-row">';
        if (urlSure(coll.url_logo)) h += '<img src="' + escAttr(coll.url_logo) + '" alt="" class="modal-coll-logo">';
        h += '<div class="modal-header-text">';
        h += '<h2 class="modal-title">' + esc(projet.nom) + '</h2>';
        h += '<span class="modal-subtitle">' + esc(coll.nom);
        if (coll.dep) h += ' — ' + esc(coll.dep);
        h += '</span>';
        if (projet.avancement) {
            h += '<span class="apercu-projet-avancement">' + jaugeHtml(projet.avancement) +
                '<span class="badge">' + esc(projet.avancement) + '</span></span>';
        }
        h += '</div>';
        h += '</div>';

        /* Infos */
        if (projet.description) h += '<p class="modal-desc">' + esc(projet.description) + '</p>';

        h += '<div class="modal-meta-grid">';
        if (projet.echelle) h += '<div class="modal-meta-item"><span class="modal-meta-label">Échelle</span><span>' + esc(projet.echelle) + '</span></div>';
        if (projet.connectivite && projet.connectivite.length) h += '<div class="modal-meta-item"><span class="modal-meta-label">Connectivité</span><span>' + projet.connectivite.map(esc).join(', ') + '</span></div>';
        if (coll.couverture) h += '<div class="modal-meta-item"><span class="modal-meta-label">Couverture</span><span>' + esc(coll.couverture) + '</span></div>';
        if (coll.statut) h += '<div class="modal-meta-item"><span class="modal-meta-label">Type</span><span>' + esc(coll.statut) + '</span></div>';
        h += '</div>';

        /* Domaines */
        if (projet.domaine && projet.domaine.length) {
            h += '<div class="modal-section"><span class="modal-section-title">Thèmes de cas d\'usage</span>';
            h += '<div class="domain-chips">';
            projet.domaine.forEach(function(d) { h += '<span class="domain-chip">' + esc(d) + '</span>'; });
            h += '</div></div>';
        }

        /* Cas d'usage */
        if (projet.cas_usages && projet.cas_usages.length) {
            h += '<div class="modal-section"><span class="modal-section-title">Cas d\'usage</span>';
            h += '<div class="modal-pills">';
            /* Nom propre au projet et avancement de chaque usage (BDD_UsagesProjets) */
            projet.cas_usages.forEach(function(cu) { h += casPillHtml(cu, true); });
            h += '</div></div>';
        }

        /* Partenaires */
        if (projet.partenaires && projet.partenaires.length) {
            h += '<div class="modal-section"><span class="modal-section-title">Partenaires</span><ul class="modal-list">';
            projet.partenaires.forEach(function(pa) {
                h += '<li>' + esc(pa.nom || '');
                if (typeof pa.role === 'string' && pa.role) h += ' <span class="modal-role">(' + esc(pa.role) + ')</span>';
                h += '</li>';
            });
            h += '</ul></div>';
        }

        /* Programmes */
        if (projet.programmes && projet.programmes.length) {
            h += '<div class="modal-section"><span class="modal-section-title">Programmes</span><ul class="modal-list">';
            projet.programmes.forEach(function(pr) { h += '<li>' + esc(pr.nom || '') + '</li>'; });
            h += '</ul></div>';
        }

        /* Documents */
        if (projet.documents && projet.documents.length) {
            h += '<div class="modal-section"><span class="modal-section-title">Documents</span><ul class="modal-list">';
            projet.documents.forEach(function(d) {
                h += '<li>' + esc(d.titre || '');
                if (typeof d.type === 'string' && d.type) h += ' <span class="modal-role">(' + esc(d.type) + ')</span>';
                h += '</li>';
            });
            h += '</ul></div>';
        }

        afficherModale(h);
        var retour = document.getElementById('modal-retour');
        if (retour) retour.addEventListener('click', function() {
            openCollModal(retourCollIds, dernierApercu ? dernierApercu.retenus : null);
        });
    }

    /* ---------- Aperçu d'une (ou de plusieurs) collectivité(s) — clic carte ----------
       Toujours affiché, même pour un seul projet : identité de la collectivité,
       puis chaque projet en carte verticale (nom, avancement, thèmes, cas d'usage)
       — aucun élément ne se partage une ligne, donc aucun chevauchement. */
    function collParId(id) {
        for (var i = 0; i < allData.collectivites.length; i++) {
            if (allData.collectivites[i].id === id) return allData.collectivites[i];
        }
        return null;
    }

    /* Rang de maturité (0 = non renseigné, 1..5) — échelle fournie par l'API */
    function niveauAvancement(av) {
        var echelle = (allData && allData.filtres.echelle_avancement) || [];
        return echelle.indexOf(av) + 1;
    }

    function jaugeHtml(av) {
        return '<span class="avancement-jauge niveau-' + niveauAvancement(av) + '" aria-hidden="true"><span></span></span>';
    }

    function casPillHtml(cu, avecAvancement) {
        var nom = typeof cu === 'object' ? cu.nom : cu;
        if (!nom) return '';
        var nomUsage = (typeof cu === 'object' && cu.nom_usage) ? cu.nom_usage : '';
        var av = (avecAvancement && typeof cu === 'object' && cu.avancement) ? cu.avancement : '';
        /* esc() n'échappe pas les guillemets : indispensable dans un attribut */
        return '<span class="cas-usage-pill"' +
            (nomUsage ? ' title="' + escAttr(nom) + '"' : '') + '>' +
            getCasEmoji(cu) + ' ' + esc(nomUsage || nom) +
            (av ? ' <small>· ' + esc(av) + '</small>' : '') + '</span>';
    }

    /* retenus : ids des projets qui passent les filtres actifs (null = tous) */
    function collectiviteHtml(coll, niveauTitre, retenus) {
        var h = '<section class="apercu-coll">';
        h += '<div class="modal-header-row">';
        if (urlSure(coll.url_logo)) h += '<img src="' + escAttr(coll.url_logo) + '" alt="" class="modal-coll-logo">';
        h += '<div class="modal-header-text">';
        h += '<' + niveauTitre + ' class="modal-title">' + esc(coll.nom) + '</' + niveauTitre + '>';
        var sous = [];
        if (coll.statut) sous.push(esc(coll.statut));
        if (coll.dep) sous.push(esc(coll.dep) + (coll.reg ? ' (' + esc(coll.reg) + ')' : ''));
        if (sous.length) h += '<span class="modal-subtitle">' + sous.join(' · ') + '</span>';
        h += '</div></div>';

        /* Identité : seulement les champs renseignés */
        var infos = [];
        if (coll.couverture) infos.push(['Couverture', esc(coll.couverture)]);
        if (coll.adresse) infos.push(['Adresse', esc(coll.adresse)]);
        if (urlSure(coll.site_web)) {
            infos.push(['Site web', '<a href="' + escAttr(coll.site_web) +
                '" target="_blank" rel="noopener noreferrer">' + esc(coll.site_web.replace(/^https?:\/\//i, '')) + '</a>']);
        }
        if (infos.length) {
            h += '<div class="modal-meta-grid apercu-infos">';
            infos.forEach(function(i) {
                h += '<div class="modal-meta-item"><span class="modal-meta-label">' + i[0] + '</span><span>' + i[1] + '</span></div>';
            });
            h += '</div>';
        }

        /* Résumé puis projets — tous les projets (aperçu complet) ; avec des
           filtres actifs, ceux qui y répondent d'abord, les autres atténués */
        var nbCas = 0;
        coll.projets.forEach(function(p) { nbCas += (p.cas_usages || []).length; });
        var dansFiltre = function(p) { return !retenus || retenus.indexOf(p.id) !== -1; };
        var nbRetenus = coll.projets.filter(dansFiltre).length;
        h += '<div class="apercu-resume">' + coll.projets.length + ' projet' + (coll.projets.length > 1 ? 's' : '') +
            ' · ' + nbCas + ' cas d\'usage</div>';
        if (nbRetenus < coll.projets.length) {
            h += '<p class="apercu-filtre">Filtres actifs : ' + nbRetenus + ' projet(s) sur ' +
                coll.projets.length + ' y répondent (les autres sont atténués).</p>';
        }
        var projetsTries = coll.projets.filter(dansFiltre).concat(
            coll.projets.filter(function(p) { return !dansFiltre(p); }));
        h += '<div class="apercu-projets">';
        projetsTries.forEach(function(p) {
            h += '<a href="#" class="apercu-projet' + (dansFiltre(p) ? '' : ' hors-filtre') +
                '" data-pid="' + p.id + '" data-coll="' + coll.id + '">';
            h += '<span class="apercu-projet-titre">' + esc(p.nom) + '</span>';
            h += '<span class="apercu-projet-avancement">' + jaugeHtml(p.avancement) +
                '<span>' + (p.avancement ? esc(p.avancement) : 'Avancement non renseigné') + '</span></span>';
            if (p.domaine && p.domaine.length) {
                h += '<span class="domain-chips">';
                p.domaine.forEach(function(d) { h += '<span class="domain-chip">' + esc(d) + '</span>'; });
                h += '</span>';
            }
            if (p.cas_usages && p.cas_usages.length) {
                h += '<span class="modal-pills">';
                p.cas_usages.forEach(function(cu) { h += casPillHtml(cu, true); });
                h += '</span>';
            }
            h += '<span class="apercu-voir">Voir le détail du projet ›</span>';
            h += '</a>';
        });
        h += '</div></section>';
        return h;
    }

    /* Modale accessible (role=dialog) : focus posé sur le cadre à l'ouverture,
       Tab bouclé dans la modale, focus rendu à l'élément d'origine à la
       fermeture. Le titre affiché nomme la modale (aria-labelledby). */
    var modale = document.getElementById('projet-modal');
    var cadreModale = modale.querySelector('.modal-card');
    var origineFocus = null;

    function modaleOuverte() { return modale.style.display !== 'none'; }

    function afficherModale(h) {
        var body = document.getElementById('modal-body');
        /* Navigation interne (aperçu ↔ détail) : on garde l'origine initiale */
        if (!modaleOuverte()) origineFocus = document.activeElement;
        body.innerHTML = h;
        var titre = body.querySelector('.modal-title');
        if (titre) titre.id = 'modal-titre';
        /* Logo introuvable : on le masque plutôt qu'afficher une image cassée */
        body.querySelectorAll('img.modal-coll-logo').forEach(function(img) {
            img.addEventListener('error', function() { img.style.display = 'none'; });
        });
        modale.style.display = 'flex';
        document.body.classList.add('modale-ouverte');
        cadreModale.scrollTop = 0;
        cadreModale.focus();
    }

    function fermerModale() {
        if (!modaleOuverte()) return;
        modale.style.display = 'none';
        document.body.classList.remove('modale-ouverte');
        var origine = origineFocus;
        origineFocus = null;
        if (origine && origine !== document.body && document.contains(origine) &&
            typeof origine.focus === 'function') {
            // Sans défilement : la page reste là où l'utilisateur l'a laissée
            origine.focus({ preventScroll: true });
        }
    }

    function focusablesModale() {
        var liste = cadreModale.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]),' +
            ' select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])');
        return Array.prototype.filter.call(liste, function(el) { return el.offsetParent !== null; });
    }

    var dernierApercu = null;  /* pour « ‹ Retour à … » depuis le détail projet */

    function openCollModal(collIds, retenus) {
        if (!allData) return;
        var colls = collIds.map(collParId).filter(Boolean);
        if (!colls.length) return;
        dernierApercu = { ids: collIds, retenus: retenus || null };
        var h = '';
        if (colls.length > 1) {
            /* Collectivités au même emplacement (marqueurs superposés) */
            h += '<h2 class="modal-title apercu-groupe-titre">' + colls.length + ' collectivités à cet endroit</h2>';
            colls.forEach(function(c) { h += collectiviteHtml(c, 'h3', retenus); });
        } else {
            h += collectiviteHtml(colls[0], 'h2', retenus);
        }
        afficherModale(h);
        document.querySelectorAll('#modal-body .apercu-projet').forEach(function(el) {
            el.addEventListener('click', function(e) {
                e.preventDefault();
                openProjetModal(parseInt(el.dataset.pid), collIds, parseInt(el.dataset.coll));
            });
        });
    }

    /* Fermer la modale (croix, clic sur le fond, Échap) ; Tab reste dedans */
    document.getElementById('modal-close').addEventListener('click', fermerModale);
    modale.addEventListener('click', function(e) {
        if (e.target === modale) fermerModale();
    });
    document.addEventListener('keydown', function(e) {
        if (!modaleOuverte()) return;
        if (e.key === 'Escape') { fermerModale(); return; }
        if (e.key !== 'Tab') return;
        var focusables = focusablesModale();
        var actif = document.activeElement;
        if (!focusables.length) { e.preventDefault(); cadreModale.focus(); return; }
        var premier = focusables[0], dernier = focusables[focusables.length - 1];
        if (!cadreModale.contains(actif)) {
            e.preventDefault(); premier.focus();
        } else if (e.shiftKey && (actif === premier || actif === cadreModale)) {
            e.preventDefault(); dernier.focus();
        } else if (!e.shiftKey && actif === dernier) {
            e.preventDefault(); premier.focus();
        }
    });

    /* ---------- Stats ---------- */
    function updateStats(filtered) {
        var nbProjets = 0, casSet = new Set(), seenP = new Set();
        filtered.forEach(function(c) {
            c.projets.forEach(function(p) {
                if (!seenP.has(p.id)) {
                    seenP.add(p.id); nbProjets++;
                    p.cas_usages.forEach(function(cu) {
                        var nom = typeof cu === 'object' ? cu.nom : cu;
                        if (nom) casSet.add(nom);
                    });
                }
            });
        });
        document.getElementById('s-collectivites').textContent = filtered.length;
        document.getElementById('s-projets').textContent = nbProjets;
        document.getElementById('s-cas-usages').textContent = casSet.size;
    }

    /* ---------- Carte (hover + couleurs par type + clic filtre) ---------- */
    /* Rayon d'un marqueur : selon le nombre de projets ET le zoom (vue France
       très dézoomée = petits points, pour limiter les recouvrements) */
    function rayonMarqueur(nbProjets) {
        var zoom = map ? map.getZoom() : 5;
        var facteur = zoom < 5 ? 0.8 : (zoom < 7 ? 1 : 1.3);
        return Math.min(5 + nbProjets * 1.5, 14) * facteur;
    }

    function infobulleCollectivite(c) {
        var h = '<strong>' + esc(c.nom) + '</strong>';
        var sous = [];
        if (c.statut) sous.push(esc(c.statut));
        if (c.dep) sous.push(esc(c.dep));
        if (sous.length) h += '<br><span class="infobulle-sous">' + sous.join(' · ') + '</span>';
        h += '<ul class="infobulle-projets">';
        c.projets.slice(0, 3).forEach(function(p) {
            h += '<li>' + esc(p.nom) + (p.avancement ? ' <em>— ' + esc(p.avancement) + '</em>' : '') + '</li>';
        });
        if (c.projets.length > 3) h += '<li><em>+ ' + (c.projets.length - 3) + ' autre(s) projet(s)</em></li>';
        h += '</ul>';
        return h;
    }

    function updateMap(filtered) {
        markersLayer.clearLayers();
        /* Collectivités au MÊME emplacement (coordonnées identiques, ex. repli
           sur la préfecture) : un seul marqueur, sinon une seule serait cliquable */
        var groupes = {}, ordre = [];
        filtered.forEach(function(c) {
            // N'afficher que les collectivités reliées à au moins un projet
            if (!(c.lat && c.lng && c.nb_projets > 0)) return;
            var cle = c.lat.toFixed(5) + ',' + c.lng.toFixed(5);
            if (!groupes[cle]) { groupes[cle] = []; ordre.push(cle); }
            groupes[cle].push(c);
        });
        var marqueurs = ordre.map(function(cle) {
            var colls = groupes[cle];
            var nb = colls.reduce(function(s, c) { return s + c.nb_projets; }, 0);
            return { colls: colls, nb: nb };
        });
        /* Les plus gros d'abord : les petits restent visibles et cliquables dessus */
        marqueurs.sort(function(a, b) { return b.nb - a.nb; });
        marqueurs.forEach(function(m) {
            var c0 = m.colls[0];
            var memeType = m.colls.every(function(c) { return c.statut === c0.statut; });
            var color = memeType ? (statutColors[c0.statut] || '#43bfb5') : '#1e2a32';
            var contenu;
            if (m.colls.length > 1) {
                contenu = '<strong>' + m.colls.length + ' collectivités à cet endroit</strong><ul class="infobulle-projets">';
                m.colls.forEach(function(c) {
                    contenu += '<li>' + esc(c.nom) + ' <em>— ' + c.nb_projets + ' projet(s)</em></li>';
                });
                contenu += '</ul>';
            } else {
                contenu = infobulleCollectivite(c0);
            }
            contenu += '<span class="infobulle-aide">Cliquer pour l\'aperçu complet</span>';

            var marker = L.circleMarker([c0.lat, c0.lng], {
                radius: rayonMarqueur(m.nb),
                fillColor: color, color: '#ffffff',
                weight: 1.5, opacity: 1, fillOpacity: 0.85
            });
            marker.nbProjets = m.nb;
            marker.bindTooltip(contenu, {
                direction: 'top', offset: [0, -6], className: 'carte-infobulle'
            });
            var ids = m.colls.map(function(c) { return c.id; });
            /* Projets visibles avec les filtres actifs (mis en avant dans l'aperçu) */
            var retenus = [];
            m.colls.forEach(function(c) { c.projets.forEach(function(p) { retenus.push(p.id); }); });
            marker.on('click', function() { openCollModal(ids, retenus); });
            markersLayer.addLayer(marker);
        });
        // Cadrage : ne tenir compte que des points métropolitains, sinon les
        // collectivités d'outre-mer (Réunion, Antilles, Guyane…) étireraient la
        // vue jusqu'à centrer la carte au milieu de l'Atlantique / l'Afrique.
        // Les marqueurs DOM-TOM restent placés (accessibles en dézoomant).
        // Vue à échelle fixe (1:32M) centrée sur la France — voir initMap().
        // On ne recadre pas sur les données (l'échelle resterait constante).
        updateMapLegend();
    }

    function updateMapLegend() {
        var el = document.getElementById('map-legend-bar');
        var statuts = Object.keys(statutColors);
        if (!statuts.length) { el.innerHTML = ''; return; }
        var html = '';
        statuts.forEach(function(s) {
            html += '<span class="map-legend-item"><span class="map-legend-dot" style="background:' + statutColors[s] + '"></span>' + esc(s) + '</span>';
        });
        el.innerHTML = html;
    }

    /* ---------- Graphiques ---------- */
    function updateCharts(filtered) {
        var seenP = new Set();
        var parConn = {}, parAv = {}, parDom = {}, parStatut = {};
        filtered.forEach(function(c) {
            parStatut[c.statut || 'Non défini'] = (parStatut[c.statut || 'Non défini'] || 0) + 1;
            c.projets.forEach(function(p) {
                if (seenP.has(p.id)) return;
                seenP.add(p.id);
                p.connectivite.forEach(function(v) { parConn[v] = (parConn[v] || 0) + 1; });
                if (p.avancement) parAv[p.avancement] = (parAv[p.avancement] || 0) + 1;
                p.domaine.forEach(function(v) { parDom[v] = (parDom[v] || 0) + 1; });
            });
        });
        renderDonut('pie-connectivite', 'legend-connectivite', parConn);
        renderDonut('pie-domaine', 'legend-domaine', parDom);
        renderDonut('pie-statut', 'legend-statut', parStatut);
        renderDonut('pie-avancement', 'legend-avancement', parAv, AVANCEMENT_COLORS);
    }

    /* ---------- Donuts ---------- */
    function renderDonut(pieId, legendId, data, colorMap) {
        var pieEl = document.getElementById(pieId);
        var legEl = document.getElementById(legendId);
        var entries = Object.entries(data).sort(function(a, b) { return b[1] - a[1]; });
        var total = entries.reduce(function(s, e) { return s + e[1]; }, 0);

        if (!total) {
            pieEl.style.background = 'var(--gray-100)';
            pieEl.innerHTML = '<span class="donut-center-text">0</span>';
            legEl.innerHTML = '<span class="empty" style="font-size:0.8rem">Aucune donnée</span>';
            return;
        }

        var gradParts = [], cumul = 0, segments = [];
        entries.forEach(function(e, i) {
            var pct = (e[1] / total) * 100;
            var color = (colorMap && colorMap[e[0]]) ? colorMap[e[0]] : PIE_COLORS[i % PIE_COLORS.length];
            gradParts.push(color + ' ' + cumul.toFixed(1) + '% ' + (cumul + pct).toFixed(1) + '%');
            segments.push({ pct: pct, cumul: cumul });
            cumul += pct;
        });
        pieEl.style.background = 'conic-gradient(' + gradParts.join(', ') + ')';

        var labelsHtml = '<span class="donut-center-text">' + total + '</span>';
        segments.forEach(function(seg) {
            if (seg.pct >= 10) {
                var midDeg = ((seg.cumul + seg.pct / 2) / 100) * 360 - 90;
                var rad = midDeg * Math.PI / 180;
                var cx = 50 + 38 * Math.cos(rad);
                var cy = 50 + 38 * Math.sin(rad);
                labelsHtml += '<span class="donut-pct" style="left:' + cx.toFixed(1) + '%;top:' + cy.toFixed(1) + '%">' + Math.round(seg.pct) + '%</span>';
            }
        });
        pieEl.innerHTML = labelsHtml;

        var html = '';
        entries.forEach(function(e, i) {
            var pct = Math.round((e[1] / total) * 100);
            var color = (colorMap && colorMap[e[0]]) ? colorMap[e[0]] : PIE_COLORS[i % PIE_COLORS.length];
            html += '<div class="pie-legend-item"><span class="pie-dot" style="background:' + color + '"></span>' +
                '<span class="pie-legend-label">' + esc(e[0]) + '</span>' +
                '<span class="pie-legend-val">' + e[1] + ' (' + pct + '%)</span></div>';
        });
        legEl.innerHTML = html;
    }

    /* ---------- Liste des projets ---------- */
    function updateProjetsList(filtered) {
        var tbody = document.getElementById('projets-table-body');
        var emptyMsg = document.getElementById('projets-list-empty');

        var rows = [], seenP = new Set();
        filtered.forEach(function(c) {
            c.projets.forEach(function(p) {
                if (seenP.has(p.id)) return;
                seenP.add(p.id);
                var casNames = p.cas_usages.map(function(cu) {
                    return typeof cu === 'object' ? cu.nom : cu;
                }).filter(Boolean);
                rows.push({
                    id: p.id,
                    nom: p.nom,
                    collectivite: c.nom,
                    dep: c.dep || '',
                    connectivite: p.connectivite.join(', '),
                    couverture: c.couverture || '',
                    cas_usages: casNames
                });
            });
        });

        if (!rows.length) {
            tbody.innerHTML = '';
            emptyMsg.style.display = '';
            return;
        }
        emptyMsg.style.display = 'none';

        var html = '';
        rows.forEach(function(r) {
            var casHtml = r.cas_usages.map(function(cu) {
                return '<span class="cas-usage-pill">' + getCasEmoji(cu) + ' ' + esc(cu) + '</span>';
            }).join('');
            html += '<tr>' +
                '<td class="td-nom"><a href="#" class="projet-link" data-pid="' + r.id + '">' + esc(r.nom) + '</a></td>' +
                '<td class="td-collectivite">' + esc(r.collectivite) + '</td>' +
                '<td>' + esc(r.dep) + '</td>' +
                '<td>' + esc(r.connectivite) + '</td>' +
                '<td>' + esc(r.couverture) + '</td>' +
                '<td class="td-cas-usage">' + (casHtml || '-') + '</td>' +
                '</tr>';
        });
        tbody.innerHTML = html;

        /* Clic sur nom de projet → modale */
        tbody.querySelectorAll('.projet-link').forEach(function(el) {
            el.addEventListener('click', function(e) {
                e.preventDefault();
                openProjetModal(parseInt(el.dataset.pid));
            });
        });
    }

    /* ---------- Ma Collectivité ---------- */
    function initMaCollectivite() {
        if (!allData) return;
        var collId = USER.collectivite_id;
        if (USER.droits === 'Administrateur') {
            var sel = document.getElementById('select-ma-coll');
            if (!sel.dataset.bound) {
                sel.addEventListener('change', function() { showCollDetail(parseInt(sel.value) || 0); });
                sel.dataset.bound = '1';
            }
            if (sel.value) showCollDetail(parseInt(sel.value));
        } else if (collId) {
            showCollDetail(collId);
        } else {
            document.getElementById('ma-coll-content').innerHTML = '<div class="empty">Aucune collectivité associée à votre compte.</div>';
        }
    }

    function showCollDetail(collId) {
        if (collMiniMap) { collMiniMap.remove(); collMiniMap = null; }
        var el = document.getElementById('ma-coll-content');
        if (!collId) { el.innerHTML = '<div class="empty">Sélectionnez une collectivité.</div>'; return; }
        var coll = allData.collectivites.find(function(c) { return c.id === collId; });
        if (!coll) { el.innerHTML = '<div class="empty">Collectivité introuvable.</div>'; return; }

        var h = '<div class="card">';
        h += '<div class="coll-detail-header-row">';
        if (urlSure(coll.url_logo)) {
            h += '<img src="' + escAttr(coll.url_logo) + '" alt="" class="coll-logo">';
        }
        h += '<div class="coll-detail-header-text">';
        h += '<h2 style="margin:0;padding:0;border:none;">' + esc(coll.nom) + '</h2>';
        h += '</div>';
        if (USER.droits === 'Administrateur' || USER.droits === 'Editeur') {
            h += '<a href="/collectivite/' + collId + '" class="btn btn-primary btn-sm">Mettre à jour mes données</a>';
        }
        h += '</div>';

        h += '<div class="coll-info-grid">';
        [['Type', coll.statut],['Couverture', coll.couverture],['SIREN', coll.siren],
         ['Département', coll.dep],['Région', coll.reg],['Adresse', coll.adresse]].forEach(function(item) {
            if (item[1]) {
                h += '<div class="coll-info-item"><span class="coll-info-label">' + item[0] + '</span>';
                h += '<span class="coll-info-value">' + esc(String(item[1])) + '</span></div>';
            }
        });
        if (urlSure(coll.site_web)) {
            h += '<div class="coll-info-item"><span class="coll-info-label">Site web</span>';
            h += '<a href="' + escAttr(coll.site_web) + '" target="_blank" rel="noopener noreferrer" class="coll-info-value" style="color:var(--fnccr-teal)">' + esc(coll.site_web) + '</a></div>';
        }
        h += '</div>';

        if (coll.lat && coll.lng) h += '<div id="coll-mini-map" class="mini-map"></div>';

        if (!coll.projets.length) {
            h += '<p class="empty">Aucun projet enregistré.</p>';
        } else {
            h += '<h3 style="margin-top:1.25rem">' + coll.projets.length + ' projet(s)</h3>';
            h += '<div class="projets-grid">';
            coll.projets.forEach(function(p) {
                h += '<div class="projet-detail-card">';
                h += '<div class="projet-detail-header"><strong>' + esc(p.nom) + '</strong>';
                if (p.avancement) h += '<span class="badge">' + esc(p.avancement) + '</span>';
                h += '</div>';
                if (p.domaine && p.domaine.length) {
                    h += '<div class="domain-chips">';
                    p.domaine.forEach(function(d) { h += '<span class="domain-chip">' + esc(d) + '</span>'; });
                    h += '</div>';
                }
                if (p.description) h += '<p class="projet-desc">' + esc(p.description) + '</p>';
                var meta = [];
                if (p.echelle) meta.push('Échelle : ' + p.echelle);
                if (p.connectivite.length) meta.push('Connectivité : ' + p.connectivite.join(', '));
                if (meta.length) h += '<div class="projet-meta">' + meta.map(esc).join(' &middot; ') + '</div>';
                [['cas_usages','Cas d\'usage','nom'],['partenaires','Partenaires','nom'],
                 ['programmes','Programmes','nom'],['documents','Documents','titre']].forEach(function(cfg) {
                    var items = p[cfg[0]];
                    if (items && items.length) {
                        h += '<div class="sous-section"><span class="sous-title">' + cfg[1] + '</span><ul class="sous-list">';
                        items.forEach(function(it) {
                            var label = typeof it === 'object' ? (it[cfg[2]] || it.nom || '') : it;
                            h += '<li>' + esc(label) + '</li>';
                        });
                        h += '</ul></div>';
                    }
                });
                h += '</div>';
            });
            h += '</div>';
        }
        h += '</div>';
        el.innerHTML = h;

        if (coll.lat && coll.lng) {
            setTimeout(function() {
                var mapEl = document.getElementById('coll-mini-map');
                if (!mapEl) return;
                collMiniMap = L.map('coll-mini-map', {
                    zoomControl: false, attributionControl: false,
                    dragging: false, scrollWheelZoom: false,
                    doubleClickZoom: false, touchZoom: false
                }).setView([coll.lat, coll.lng], 12);
                L.tileLayer(TUILES_OSM, { maxZoom: 18 }).addTo(collMiniMap);
                L.marker([coll.lat, coll.lng]).addTo(collMiniMap);
            }, 100);
        }
    }

    /* ---------- Init ---------- */
    initMap();
    loadData();
})();
