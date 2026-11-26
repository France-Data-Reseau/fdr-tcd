// Filtres de la page de restitution (static/js/filtres_restitution.js).
// Données synthétiques uniquement.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { chargerModule, plat } from './charger.mjs';

const { casVisible, projetRetenu, filtrerCollectivites } = chargerModule(
    'filtres_restitution.js', 'FiltresRestitution');

function projet(id, champs) {
    return Object.assign({ id, nom: 'Projet ' + id, domaine: [], connectivite: [],
        avancement: '', cas_usages: [] }, champs);
}

const COLLECTIVITES = [
    { id: 1, nom: 'Ville Exemple', statut: 'Commune', couverture: 'Communale', dep: '33',
      reg: 'Nouvelle-Aquitaine', lat: 44.8, lng: -0.6, adresse: '1 place', siren: 1,
      site_web: 'https://ville.exemple.fr', url_logo: 'https://ville.exemple.fr/logo.png',
      projets: [
          projet(10, { domaine: ['Éclairage'], connectivite: ['LoRaWAN'], avancement: 'Emergence',
              cas_usages: [{ nom: 'Éclairage intelligent' }] }),
          projet(11, { domaine: ['Eau', 'Déchets'], connectivite: ['5G'],
              avancement: 'Expérimentation', cas_usages: ['Télérelève'] }),
      ] },
    { id: 2, nom: 'Agglo Test', statut: 'EPCI', couverture: 'Départementale', dep: '18',
      reg: 'Centre-Val de Loire', lat: 47, lng: 2.4, adresse: '', siren: 2, site_web: '',
      projets: [projet(20, { domaine: ['Eau'], connectivite: ['LoRaWAN'], avancement: 'Emergence',
          cas_usages: [{ nom: 'Télérelève' }, 'Capteurs'] })] },
    { id: 3, nom: 'Syndicat Sans Projet', statut: 'Syndicat', couverture: 'Départementale',
      dep: '', reg: '', lat: 0, lng: 0, adresse: '', siren: 0, site_web: '', projets: [] },
];

const ids = (liste) => plat(liste).map((c) => c.id);
const projetsDe = (liste) => plat(liste).map((c) => c.projets.map((p) => p.id));

test('sans aucun filtre : toutes les collectivités, même sans projet', () => {
    const r = filtrerCollectivites(COLLECTIVITES, {});
    assert.deepEqual(ids(r), [1, 2, 3]);
    assert.deepEqual(plat(r).map((c) => c.nb_projets), [2, 1, 0]);
});

test('couverture et type de collectivité : filtres de collectivité, projets intacts', () => {
    assert.deepEqual(ids(filtrerCollectivites(COLLECTIVITES, { couverture: 'Départementale' })),
        [2, 3]);
    assert.deepEqual(ids(filtrerCollectivites(COLLECTIVITES, { statut: 'Syndicat' })), [3]);
    const r = filtrerCollectivites(COLLECTIVITES, { statut: 'Commune' });
    assert.deepEqual(projetsDe(r), [[10, 11]]);
});

test('un filtre de projet retire les collectivités sans projet retenu', () => {
    const r = filtrerCollectivites(COLLECTIVITES, { domaine: 'Eau' });
    assert.deepEqual(ids(r), [1, 2]);
    assert.deepEqual(projetsDe(r), [[11], [20]]);
    assert.deepEqual(plat(r).map((c) => c.nb_projets), [1, 1]);
});

test('connectivité et avancement', () => {
    assert.deepEqual(projetsDe(filtrerCollectivites(COLLECTIVITES, { connectivite: 'LoRaWAN' })),
        [[10], [20]]);
    assert.deepEqual(projetsDe(filtrerCollectivites(COLLECTIVITES,
        { avancement: 'Expérimentation' })), [[11]]);
});

test("cas d'usage cochés : forme objet { nom } et forme texte acceptées", () => {
    assert.deepEqual(projetsDe(filtrerCollectivites(COLLECTIVITES, { cas: ['Télérelève'] })),
        [[11], [20]]);
    assert.deepEqual(projetsDe(filtrerCollectivites(COLLECTIVITES, { cas: ['Capteurs'] })), [[20]]);
    // Plusieurs cas cochés : un seul suffit (OU)
    assert.deepEqual(ids(filtrerCollectivites(COLLECTIVITES,
        { cas: ['Éclairage intelligent', 'Capteurs'] })), [1, 2]);
});

test('filtres combinés (ET) et combinaison sans résultat', () => {
    const r = filtrerCollectivites(COLLECTIVITES,
        { domaine: 'Eau', connectivite: 'LoRaWAN', avancement: 'Emergence', cas: ['Télérelève'] });
    assert.deepEqual(projetsDe(r), [[20]]);
    assert.deepEqual(plat(filtrerCollectivites(COLLECTIVITES,
        { statut: 'Commune', connectivite: 'Sigfox' })), []);
});

test('champs recopiés : ceux attendus par la carte, sans le logo', () => {
    const [c] = plat(filtrerCollectivites(COLLECTIVITES, { statut: 'Commune' }));
    assert.deepEqual(Object.keys(c).sort(), ['adresse', 'couverture', 'dep', 'id', 'lat', 'lng',
        'nb_projets', 'nom', 'projets', 'reg', 'site_web', 'siren', 'statut'].sort());
});

test('les données reçues ne sont jamais modifiées', () => {
    const avant = JSON.stringify(COLLECTIVITES);
    filtrerCollectivites(COLLECTIVITES, { domaine: 'Eau', cas: ['Télérelève'] });
    assert.equal(JSON.stringify(COLLECTIVITES), avant);
});

test('projetRetenu : critères vides = projet retenu', () => {
    const criteres = { domaine: '', connectivite: '', avancement: '', cas: [] };
    assert.equal(projetRetenu(COLLECTIVITES[0].projets[0], criteres), true);
});

test("casVisible : filtre en cascade thème → cas d'usage", () => {
    const themes = { 'Télérelève': ['Eau'], 'Capteurs': ['Eau', 'Déchets'] };
    assert.equal(casVisible('Télérelève', '', themes), true);
    assert.equal(casVisible('Télérelève', 'Eau', themes), true);
    assert.equal(casVisible('Télérelève', 'Déchets', themes), false);
    assert.equal(casVisible('Capteurs', 'Déchets', themes), true);
    assert.equal(casVisible('Inconnu', 'Eau', themes), false);
    assert.equal(casVisible('Inconnu', 'Eau', undefined), false);
});
