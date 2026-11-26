// Formulaire d'un cas d'usage de projet : curseur d'avancement.
// Sans JS, le curseur reste utilisable (valeur envoyée : 0 à 5) ; le script
// affiche le libellé courant, colore la piste et rend les repères cliquables.
(function () {
    var curseur = document.getElementById('avancement_niveau');
    if (!curseur) return;
    var valeur = document.getElementById('avancement-valeur');
    var reperes = document.querySelectorAll('.avancement-repere');
    var libelles = Array.prototype.map.call(reperes, function (r) { return r.textContent.trim(); });

    function maj() {
        var n = parseInt(curseur.value, 10) || 0;
        // Classe niveau-N : remplissage de la piste (voir style.css)
        curseur.className = curseur.className.replace(/\bniveau-\d+\b/g, '').trim() + ' niveau-' + n;
        if (libelles[n]) {
            valeur.textContent = libelles[n];
            curseur.setAttribute('aria-valuetext', libelles[n]);
        }
        reperes.forEach(function (r) {
            r.classList.toggle('actif', parseInt(r.getAttribute('data-niveau'), 10) === n);
        });
    }

    curseur.addEventListener('input', maj);
    reperes.forEach(function (r) {
        // Les repères sont dans un conteneur aria-hidden : un clic souris ne
        // doit pas leur donner le focus (le navigateur le signalerait), le
        // curseur le reçoit directement — sans anneau de focus, comme avant
        r.addEventListener('mousedown', function (e) { e.preventDefault(); });
        r.addEventListener('click', function () {
            curseur.value = r.getAttribute('data-niveau');
            maj();
            curseur.focus({ focusVisible: false });
        });
    });
    maj();
})();
