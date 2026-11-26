# Écarts d'interface V2 par rapport à la v1

> Règle absolue n°4 d'`AGENTS.md` : l'interface de la V2 est **strictement identique à
> la v1** ; tout changement visible est proposé à Victor, jamais imposé. Ce registre
> recense les écarts **validés par Victor** (date, écran, commit), puis les propositions
> **en attente** de sa décision. Tout nouvel écart validé s'ajoute ici, avec son commit.
> Les changements de sécurité, d'accessibilité ou de performance qui ont un effet
> visible y figurent aussi (§2 bis) ; seuls ceux sans AUCUN effet visible sont omis.

## 1. Écarts validés par Victor

### Septembre 2026 (consolidation)

| Date | Écran | Écart | Commit |
|---|---|---|---|
| 03/09/2026 | Navigation, liens | URLs applicatives renommées : `/cartographie` (ex-restitution) et `/contribution` (ex-complétion) | `01f7d94` |
| 03/09/2026 | Pages d'erreur | Erreurs 404 et 403 affichées dans une page à l'habillage de l'application | `8fac918` |
| 03/09/2026 | Connexion | Liste fermée : un email inconnu de l'IdP revient sur `/login` avec un message ; lien d'inscription masqué | `7874f64` |

### Novembre 2026 (évolution « usages par projet »)

| Date | Écran | Écart | Commit |
|---|---|---|---|
| 23/11/2026 | Toutes les pages (en-tête, pied de page) | **Habillage FDR** : titre « Cartographie Collaborative des projets Territoires Connectés et Durables (TCD) », logo France Data Réseau à côté du logo FNCCR, pied de page « FNCCR · France Data Réseau — Observatoire des Territoires Connectés ». Effet sur mobile (en-tête deux fois plus haut à 375 px) relevé après la validation : §2 « En-tête sur mobile » | version FNCCR du 25/11/2026 |
| 23/11/2026 | `/cartographie`, filtres | **Filtre thème → cas d'usage** : une fois un thème choisi, la liste des cas d'usage ne propose que ceux de ce thème (les cas masqués sont décochés) | version FNCCR du 25/11/2026 |
| 23/11/2026 | Fiche projet, formulaire d'usage, détail d'un projet sur la carte | **Usages par projet** : avancement, connectivités et solutions du projet compilés et affichés en lecture seule ; liste des cas d'usage du projet avec leurs valeurs et un lien « Modifier » / « À compléter » ; nouveau formulaire d'usage (`/projet/{id}/usage/{cas_id}`) | version FNCCR du 25/11/2026 |
| 23/11/2026 | Fiche projet, formulaire d'usage | Bloc des cas d'usage remonté juste après la description (avec emoji, jauge d'avancement et bouton « Ajouter un cas d'usage ») ; nom propre au projet, description, création d'une solution depuis le formulaire ; nom propre affiché sur la carte | version FNCCR du 25/11/2026 |
| 23/11/2026 | Ajout de cas d'usage, carte | Ajout guidé : le formulaire du cas ajouté s'ouvre aussitôt, plusieurs ajouts s'enchaînent (« Enregistrer et passer au suivant », « Compléter plus tard ») ; emojis des cas d'usage revus (source unique, aussi sur la carte) | version FNCCR du 25/11/2026 |
| 23/11/2026 | Formulaire d'usage ; filtres de la carte | **Curseur d'avancement** : saisie au curseur (0 = non renseigné, puis les 5 crans de maturité) ; curseur de la carte dans l'ordre de maturité | version FNCCR du 25/11/2026 |
| 23/11/2026 | `/cartographie` | **Aperçu des collectivités** : au clic, aperçu complet (identité, projets, avancement, thèmes, cas d'usage), infobulle enrichie, retour du détail projet vers l'aperçu (« Retour à … »), projets répondant aux filtres actifs mis en avant ; libellé « Thème(s) de cas d'usage », rôles des partenaires et types de documents lisibles | version FNCCR du 25/11/2026 |
| 23/11/2026 | `/cartographie` | **Regroupement des marqueurs** : collectivités situées au même emplacement regroupées | version FNCCR du 25/11/2026 |
| 23/11/2026 | Fiche projet, formulaire d'usage | **Retrait** d'un cas d'usage ajouté par mégarde, avec confirmation ; rien n'est supprimé (le cas revient avec ses informations s'il est ajouté de nouveau) | version FNCCR du 25/11/2026 |

### 25/11/2026 — quatre changements approuvés par Victor

Intégrés à la version FNCCR du 25/11/2026.

| Date | Écran | Écart |
|---|---|---|
| 25/11/2026 | Toutes les pages, à 640 px de large ou moins | **Affichage mobile réparé** : carte en pleine largeur, ligne d'usage du projet repliée avec ses actions dessous, pilules de la modale qui passent à la ligne, modale ouverte devant l'en-tête. Rien ne change sur ordinateur |
| 25/11/2026 | Toutes les pages | **Contrastes WCAG** : texte foncé `#1e2a32` sur le teal des boutons principaux, gris plus foncé pour les métadonnées, teal foncé lisible sur teal clair (badges, pilules, messages de succès), contour de focus visible |
| 25/11/2026 | `/cartographie` ; formulaires projet, usage et collectivité | **Messages d'erreur de la carte** distincts (session expirée avec lien de reconnexion, trop de requêtes, indisponibilité) avec bouton « Réessayer » ; **avertissement de saisie non enregistrée** en quittant la page, et confirmation de « Retirer » complétée quand le formulaire a été modifié |
| 25/11/2026 | Toutes les pages | **Police Inter auto-hébergée** : même rendu pour les caractères latins (limite des autres alphabets : §2), plus aucun appel à un service de polices tiers |

## 2. À proposer à Victor

Aucun de ces changements n'est fait : chacun attend une décision.

| Sujet | Constat | Proposition |
|---|---|---|
| En-tête sur mobile (habillage FDR du 23/11/2026) | À 375 px de large (mesuré sur `/login`, toutes les pages partagent cet en-tête), l'en-tête passe de 56 à 117 px de haut : le second logo réduit la place du titre, plus long, qui s'écrit sur 5 lignes (130 px de large au lieu de 268) ; le pied de page passe de 68 à 88 px (2 lignes) ; le contenu descend d'autant (carte de connexion : 61 px plus bas). Rien ne change à 1280 px. Captures avant / après à montrer à Victor | (a) Accepter ; (b) en-tête compact sous 640 px : logos réduits et titre court (« Cartographie TCD ») ou coupé sur 2 lignes ; (c) logo France Data Réseau masqué sous 640 px, titre inchangé |
| Compteur de collectivités (carte) | Sans filtre, le compteur inclut les collectivités sans projet, qui ne sont pas dessinées ; avec un filtre, il les exclut | Ne compter que les collectivités qui ont un projet, ou renommer l'indicateur |
| Couleurs d'avancement | Les couleurs du donut suivent le rang d'effectif : une même étape change de couleur selon le filtre | Dégradé de maturité fixe sur les 5 étapes, légende ordonnée |
| Multi-sélections | Listes à Ctrl/Cmd + clic (connectivités, solutions, départements, contrats) : un clic simple efface sans prévenir les choix qui ne sont plus visibles | Résumé « N sélectionné(s) » sous chaque liste ; à terme, cases à cocher filtrables |
| Vocabulaire et titres de pages | Les documents parlent de « restitution » et « complétion », l'interface de « cartographie » et « contribution » ; « domaines » sous le libellé « Thème(s) » ; une même destination porte plusieurs noms ; deux pages différentes s'intitulent « FNCCR — Accueil » | Vocabulaire unique et titres de pages distincts |
| Attribution OpenStreetMap | Attribution réduite à « © OpenStreetMap », absente de la mini-carte (licence ODbL) | « © les contributeurs d'OpenStreetMap » avec un lien, mini-carte comprise |
| Légende « plusieurs types » | Le marqueur d'une collectivité qui regroupe plusieurs types (couleur `#1e2a32`) n'a pas d'entrée dans la légende | Ajouter l'entrée à la légende |
| Alternative clavier aux marqueurs | Les marqueurs ne sont pas atteignables au clavier : l'aperçu d'une collectivité n'est accessible qu'à la souris | Par exemple, une cellule « Collectivité » cliquable dans le tableau des projets |
| Groupe « Sans thème » | Un cas d'usage sans thème ne peut plus être sélectionné (4 cas en production) ; le recréer par son nom avec un thème lui attribue ce thème et le rend de nouveau sélectionnable | Groupe « Sans thème » dans la sélection, ou thème rendu obligatoire (et attribuer un thème aux 4 cas dans Grist) |
| Pagination de `/admin` | La console liste tous les comptes sur une seule page | Pagination ou filtre par droit quand la liste s'allonge |
| Projets hors filtre (aperçu d'une collectivité sur la carte) | Opacité 0,55 : textes des cartes de projet hors filtre à 1,8–3,4:1 (2,3:1 en moyenne), alors que ce sont des liens actifs (seuil 4,5:1) | (a) Garder 0,55 ; (b) opacité 0,72 : au moins 3,2:1, rien d'autre ne change ; (c) couleurs atténuées dédiées sans opacité (texte gris-500, fond gris-50, bordure en pointillés) : au moins 4,5:1. 4,5:1 par la seule opacité exige au moins 0,89 |
| Coquille de l'écran de connexion | Le sous-titre écrit « Connectez-vous avec France Data Reseau. » sans accent, alors que le bouton, l'en-tête et le pied de page écrivent « France Data Réseau » | Corriger l'accent |
| Croix de fermeture de la modale (au-dessus de 640 px) | Page en haut, le haut de la modale (aperçu d'une collectivité, fiche projet) passe sous l'en-tête : la croix est masquée, en partie à 800×600, entièrement pour la fiche projet à 1280×720, 1366×768 et 1024×768 — et le focus clavier tombe dessus (WCAG 2.4.11). Corrigé à 640 px ou moins seulement | Faire passer la modale devant l'en-tête à toutes les largeurs (l'en-tête passe alors sous le voile assombri), ou décaler la modale sous l'en-tête |
| Défilement horizontal entre 641 et ~850 px | L'en-tête (nom, organisation, « Menu principal ») ne se compresse pas : toutes les pages connectées défilent horizontalement (jusqu'à 716 px avec un nom court, 849 px avec une organisation de 40 caractères : tablettes en portrait comprises). Défaut antérieur | En-tête compressible : nom et organisation coupés par des points de suspension, et, entre 641 et ~860 px, icône seule pour « Menu principal » |
| Contrastes restants (hors des quatre points approuvés) | Mesurés à 1280×900 : teal `#43bfb5` sur blanc 2,24:1 (« Menu principal », chiffres clés, compteurs, lien « site web » de Ma Collectivité) ; teal foncé `#339e95` sur blanc 3,25:1 (liens projets, métadonnées, valeur d'avancement, repère actif ; lien « Voir le détail du projet › » de l'aperçu d'une collectivité, sur gris-50) ; boutons « Modifier » / « À compléter » 2,89:1 ; croix de la modale et « Aucune donnée » 2,65:1 ; icône « i » du bandeau 2,24:1 ; badge blanc sur rouge de `/admin` 4,27:1 ; infobulle de la carte 4,04:1 ; onglets inactifs et pied de page sur le dégradé 2–3,5:1. Défauts antérieurs | Teal texte `#1f6f68` pour les textes teal sur fond clair ; boutons de liste rendus à leur gris d'origine ; gris-500 pour la croix et « Aucune donnée » ; texte foncé sur l'icône « i » ; rouge des badges plus foncé ; infobulle opaque. Onglets et pied de page : fond plus sombre nécessaire (le blanc pur ne dépasse pas ~3:1 sur le dégradé) |
| Badge de notification du menu administrateur | Le nombre de comptes en attente s'affiche en gris sur rouge (1,14:1, quasi invisible) : une règle générale du menu écrase le blanc prévu par le gabarit. Le libellé voisin reste lisible. Défaut antérieur | Rétablir le chiffre blanc prévu (4,27:1, comme sur `/admin`) |
| Police Inter : alphabets non latins | Seuls les sous-ensembles latin et latin étendu sont auto-hébergés : grec, cyrillique, une partie du vietnamien et « № » s'affichent en police système (Segoe UI sous Windows), contre Inter auparavant. Aucun texte de l'interface n'est concerné, seulement d'éventuelles saisies | (a) Ajouter les 5 fichiers officiels manquants (cyrillic-ext, cyrillic, greek-ext, greek, vietnamese), téléchargés seulement par une page qui contient ces caractères ; (b) accepter la limite |
| Message après la création d'un cas d'usage homonyme | Un cas existant de même nom est lié au lieu d'être dupliqué (et reçoit le thème saisi s'il n'en avait aucun), mais le message reste « Cas d'usage créé et lié au projet ! » | Message distinct : « Cas d'usage existant « X » lié au projet » (ou « … déjà lié au projet ») |
| Onglets « Général » / « Ma Collectivité » au clavier (`/cartographie`) | Les deux onglets sont dans l'ordre de tabulation (inchangé ; seuls les rôles ARIA tablist/tab, non perceptibles à l'écran, ont été ajoutés) | Motif ARIA des onglets : seul l'onglet actif dans l'ordre de tabulation, flèches gauche/droite, Début/Fin pour passer d'un onglet à l'autre (essayé pendant les correctifs, retiré avant déploiement faute d'accord) |

## 2 bis. Changements visibles en place pour raison de sécurité (ou d'accessibilité), à faire valider

Faits pendant les correctifs d'audit (novembre 2026), parce que l'état précédent exposait
une faille ou divulguait des informations ; chacun a un repli possible sur la version
d'origine si Victor le préfère (sauf mention).

| Écran | Avant | Maintenant | Raison |
|---|---|---|---|
| Fenêtre de détail de la carte (aperçu d'une collectivité, fiche projet), au clavier | À l'ouverture, le focus restait sur le lien cliqué ; la touche Tab parcourait la page derrière le voile assombri (éléments invisibles) | Le focus entre dans la fenêtre (sans contour au clic souris), Tab reste dans la fenêtre, Échap ou la croix la ferment et le focus revient sur le lien d'origine sans faire défiler la page | Accessibilité (défaut hérité de la v1 relevé par l'audit, plan P1) ; rendu à la souris inchangé. Repli possible : retirer la prise du focus et le piège Tab, garder Échap et les rôles ARIA |
| Erreurs 422, 413 et 500 | 422 : JSON brut de FastAPI (nom du champ et valeur saisie) ; 500 : texte anglais « Internal Server Error » ; corps trop gros : page « Erreur » en 400 | Pages « Requête invalide », « Requête trop volumineuse », « Erreur interne » à l'habillage de l'application, comme les 404/403 validées le 03/09/2026 | Erreurs sobres (le 422 brut divulguait la saisie). Repli possible pour la 500 |
| `/inscription` (liste fermée) | Formulaire affiché ; message neutre annonçant un email | 404 tant que `INSCRIPTION_OUVERTE=false` ; message neutre réécrit (l'application n'envoie aucun email) | Liste fermée ; message faux corrigé |
| Lien ou favori vers `/logout` | Déconnectait | Renvoie à l'accueil sans déconnecter ; la déconnexion se fait par le bouton du menu (formulaire POST au rendu identique) | Une image ou un lien piégé ne peut plus déconnecter. Pas de repli (rouvrirait la déconnexion forcée) |
| Connexion SSO (`/auth/sso`, retour sur `/auth/callback`), au-delà de 20 requêtes par minute depuis une même adresse | Aucune limite | Page « Trop de tentatives — patientez une minute puis réessayez. » (429, même habillage que les autres erreurs) ; en usage normal (une connexion par journée de travail), jamais atteinte | Limitation de débit : chaque passage sollicite l'IdP et Grist. Repli possible : relever ou retirer `LIMITE_SSO` (`app/api/auth.py`) |
