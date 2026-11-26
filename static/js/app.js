// Scripts communs (externalisés de base.html v1 — comportement identique).
// CSP : aucun script inline dans les templates.

// --- Saisie non enregistrée ---
// Les formulaires d'édition portent l'attribut data-saisie-protegee. Leur état
// est mémorisé au chargement ; s'il a changé, quitter la page sans l'envoyer
// déclenche l'avertissement du navigateur, et la confirmation des boutons
// data-confirmer (ex. « Retirer ») précise que la saisie sera perdue.
var AVERTISSEMENT_SAISIE = 'Attention : vos modifications non enregistrées seront perdues.';
var envoiEnCours = false;

function etatFormulaire(form) {
    var valeurs = [];
    Array.prototype.forEach.call(form.elements, function (el) {
        if (!el.name || el.disabled || el.hasAttribute('data-bouton-clique')) return;
        if (el.type === 'submit' || el.type === 'button' || el.type === 'reset' || el.type === 'file') return;
        if ((el.type === 'checkbox' || el.type === 'radio') && !el.checked) return;
        if (el.tagName === 'SELECT' && el.multiple) {
            Array.prototype.forEach.call(el.options, function (opt) {
                if (opt.selected) valeurs.push(el.name + '=' + opt.value);
            });
            return;
        }
        valeurs.push(el.name + '=' + el.value);
    });
    return valeurs.join('\u0000');
}

var formulairesProteges = [];
document.querySelectorAll('form[data-saisie-protegee]').forEach(function (form) {
    formulairesProteges.push({ form: form, initial: etatFormulaire(form) });
});

// Formulaires protégés modifiés depuis le chargement (sauf celui donné)
function saisieModifiee(sauf) {
    return formulairesProteges.some(function (f) {
        return f.form !== sauf && etatFormulaire(f.form) !== f.initial;
    });
}

window.addEventListener('beforeunload', function (e) {
    if (envoiEnCours || !saisieModifiee(null)) return;
    e.preventDefault();
    e.returnValue = '';  // navigateurs anciens : déclenche l'avertissement
});

// Anti double-soumission : désactive les boutons submit au premier envoi.
// Un bouton désactivé n'est PAS transmis avec le formulaire : le name/value du
// bouton cliqué (ex. action=autre « … et continuer ») est donc recopié dans un
// champ caché, sinon le serveur ne saurait pas quel bouton a été utilisé.
document.addEventListener('submit', function (e) {
    var form = e.target;
    // Envoi volontaire : la page quitte sans avertissement de saisie
    envoiEnCours = true;
    form.querySelectorAll('input[data-bouton-clique]').forEach(function (ancien) {
        ancien.remove();
    });
    var bouton = e.submitter;
    if (bouton && bouton.name) {
        var champ = document.createElement('input');
        champ.type = 'hidden';
        champ.name = bouton.name;
        champ.value = bouton.value;
        champ.setAttribute('data-bouton-clique', '');
        form.appendChild(champ);
    }
    // form.elements inclut les boutons rattachés par l'attribut form=
    // (ex. « Retirer » de la fiche projet, placé hors de son formulaire)
    Array.prototype.forEach.call(form.elements, function (el) {
        if (el.type === 'submit') {
            el.disabled = true;
            el.style.opacity = '0.6';
        }
    });
    if (bouton) {
        bouton.disabled = true;
        bouton.style.opacity = '0.6';
    }
});

// Retour navigateur (page restaurée depuis le cache) : boutons réactivés,
// sinon le formulaire ne pourrait plus être envoyé.
window.addEventListener('pageshow', function (e) {
    if (!e.persisted) return;
    envoiEnCours = false;
    document.querySelectorAll('input[data-bouton-clique]').forEach(function (champ) {
        champ.remove();
    });
    document.querySelectorAll('button[type="submit"], input[type="submit"]').forEach(function (btn) {
        btn.disabled = false;
        btn.style.opacity = '';
    });
});

// Confirmation avant une action irréversible : <button data-confirmer="Texte">
// (le formulaire n'est pas envoyé si l'utilisateur annule). Si un formulaire
// d'édition de la page a été modifié, le message le signale.
document.addEventListener('click', function (e) {
    var cible = e.target.closest('[data-confirmer]');
    if (!cible) return;
    var message = cible.getAttribute('data-confirmer');
    if (saisieModifiee(cible.form || null)) {
        message += '\n\n' + AVERTISSEMENT_SAISIE;
    }
    if (!window.confirm(message)) {
        e.preventDefault();
    }
});
