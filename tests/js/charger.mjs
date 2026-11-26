// Charge un module navigateur de static/js/ (script classique qui déclare une
// variable globale) dans un contexte isolé, comme le ferait la page : aucune
// dépendance au DOM ni au système de modules de Node.
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

export function chargerModule(fichier, nomGlobal) {
    const url = new URL(`../../static/js/${fichier}`, import.meta.url);
    const contexte = vm.createContext({});
    vm.runInContext(readFileSync(url, 'utf8'), contexte, { filename: fichier });
    const module = contexte[nomGlobal];
    if (!module) throw new Error(`${fichier} ne déclare pas ${nomGlobal}`);
    return module;
}

// Les objets créés dans le contexte isolé ont leurs propres prototypes :
// comparaison sur leur forme JSON.
export const plat = (valeur) => JSON.parse(JSON.stringify(valeur));
