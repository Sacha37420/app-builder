"""Mode direct : la conduite d'un petit modèle (fiche `direct: True`, moteur `modal`).

Constat (2026-12-30, Qwen3 4B, une heure d'échanges, 0 modèle créé) : avec le prompt et l'outil
polymorphe `proposer_operations` des grands modèles, il décrivait ses opérations en prose sans
appeler l'outil, affirmait les avoir appliquées, redemandait un accord à chaque message, et ses
rares appels échouaient sur la forme (accent dans un nom de projet, `data` en trop).

Ici :
- **des outils par intention** (`ecrire_modeles`, `ecrire_api`…), arguments simples et typés ; ce module
  les traduit en opérations I2 ordinaires, contrôlées comme celles de tout le monde (api/controle.py) ;
- **appel d'outil imposé** (`tool_choice: required`) : le modèle ne peut plus répondre à côté ; parler
  est aussi un outil, `repondre`, qui termine le tour ;
- **la forme est l'affaire du serveur** : accents, casse, pluriels, types synonymes, références vers un
  modèle pas encore créé (posées dès qu'il l'est) ;
- **`repondre` sans avoir rien écrit** est renvoyé une fois au modèle si le message demandait une
  action ou si sa réponse prétend en avoir fait une ;
- **un historique court** : la spec fait mémoire, les longues réponses passées ne repartent pas.

Les propositions sans suppression portent `auto: true` : l'interface les applique aussitôt (annulable).
Un groupe d'accès n'est retenu que si l'utilisateur l'a écrit lui-même : un modèle n'invente pas une porte.
"""
import re
import unicodedata

from .. import budget, conformite, controle, patching
from . import outils

HISTORIQUE_MESSAGES = 8
HISTORIQUE_CARACTERES = 300
MAX_OPERATIONS = 200          # plafond de POST /api/apps/<id>/operations/

REGLES = """Tu construis la spécification d'une application avec tes outils. L'utilisateur te parle ; toi, tu écris dans la spécification.

RÈGLE N° 1 : AGIS D'ABORD. Dès que tu peux déduire quelque chose du message, écris-le avec les outils dans ce tour, sans demander la permission. Choisis toi-même les détails manquants (types, champs utiles, routes) : tout est annulable et corrigeable.
- Ne demande jamais « est-ce correct ? », « voulez-vous que je… ? », ni une validation.
- Ne décris jamais une modification sans l'avoir faite : rien n'existe tant que l'outil n'a pas répondu ok.
- « oui », « continue », « vas-y » : fais l'étape suivante.

Pour une nouvelle application, enchaîne dans le même tour : definir_application, ecrire_modeles (TOUS les modèles d'un coup, avec champs et relations), ecrire_api, ecrire_pages, puis repondre.
Si l'utilisateur vise une seule chose, ne fais que celle-là.
Si un outil signale une erreur, corrige et rappelle-le.
Termine toujours par repondre : une à trois phrases sur ce que tu viens de faire, et au plus une question vraiment utile.

Règles du lab :
- Les comptes et la connexion existent déjà : pas de modèle Utilisateur, User, Rôle ni Profil.
- Groupe d'accès : seulement un groupe nommé par l'utilisateur. S'il n'y en a pas, demande-le à la fin, dans repondre.
- Un fichier (PDF, photo, trace GPX) est un champ de type fichier ; un lieu est un champ point ; un tracé est un champ trace.
- Une liste fermée de valeurs est un champ choix avec ses valeurs, pas un modèle.
- Une donnée calculable d'un modèle (distance, prix, durée) est un champ, pas un modèle.
- Un site ou service extérieur, une autre application du lab, une tâche de fond : ecrire_connexions.

Lire l'état : Modele(champ:type!,…;→AutreModele) ; « ! » = obligatoire, « → » = relation."""

# ── Vocabulaire simple → métamodèle ───────────────────────────────────────────
TYPES = {'texte': 'string', 'texte_long': 'text', 'entier': 'int', 'decimal': 'decimal', 'oui_non': 'bool',
         'date': 'date', 'date_heure': 'datetime', 'email': 'email', 'lien': 'url', 'choix': 'enum',
         'fichier': 'storage_file', 'point': 'geo_point', 'trace': 'geometry', 'json': 'json', 'secret': 'secret'}
RELATIONS = {'vers_un': 'FK', 'vers_plusieurs': 'M2M', 'un_pour_un': 'O2O'}
ACCES = {'proprietaire': {'scope': 'owner', 'owner_field': 'owner_email'}, 'groupe': {'scope': 'group'}}
OPERATIONS_API = {'lister': ('GET', False, 'list'), 'creer': ('POST', False, 'create'),
                  'lire': ('GET', True, 'retrieve'), 'modifier': ('PATCH', True, 'partial_update'),
                  'supprimer': ('DELETE', True, 'delete')}
COMPOSANTS = {'tableau': 'table', 'formulaire': 'form', 'fiche': 'card', 'graphique': 'chart', 'carte': 'map',
              'calendrier': 'calendar', 'kanban': 'kanban', 'fichiers': 'file_browser', 'pdf': 'pdf_viewer',
              'texte': 'markdown', 'autre': 'custom'}
DISPOSITIONS = {'liste': 'list', 'detail': 'detail', 'formulaire': 'form', 'tableau_de_bord': 'dashboard',
                'mixte': 'mixed', 'reglages': 'settings'}
GENRES = {'modele': 'modele', 'champ': 'champ', 'relation': 'relation', 'route_api': 'endpoint', 'page': 'page',
          'regle': 'regle', 'groupe_acces': 'groupe_requis', 'tache': 'job', 'service_externe': 'api_externe'}
_COMPTES = {'user', 'users', 'utilisateur', 'role', 'permission', 'profil', 'profile', 'compte'}


def _s(description='', enum=None):
    s = {'type': 'string'}
    if description:
        s['description'] = description
    if enum:
        s['enum'] = list(enum)
    return s


def _liste(items, description=''):
    return {'type': 'array', 'items': items, **({'description': description} if description else {})}


def _objet(requis, **proprietes):
    return {'type': 'object', 'additionalProperties': False, 'required': list(requis), 'properties': proprietes}


# Pas de minItems/maxItems/pattern : la grammaire du serveur de modèle ne les prend pas tous.
OUTILS = [
    ('definir_application', "Nomme et décrit l'application. Seulement les propriétés à changer.",
     _objet((), titre=_s('Titre lisible, ex. « Mes randonnées »'),
            nom_de_projet=_s('Adresse courte en minuscules et tirets, ex. mes-randonnees'),
            description=_s('Ce que fait l’application, 1 à 3 phrases'),
            groupes=_liste(_s(), 'Groupes d’accès nommés par l’utilisateur, sinon vide'),
            envoie_des_emails={'type': 'boolean'})),
    ('ecrire_modeles', 'Crée ou complète des modèles de données, avec leurs champs et relations. Tous en un appel.',
     _objet(('modeles',), modeles=_liste(_objet(
         ('nom', 'champs'), nom=_s('PascalCase singulier sans accent, ex. Randonnee'), description=_s(),
         acces=_s('proprietaire : chacun ne voit que ses lignes ; groupe : tous les membres voient tout', ACCES),
         champs=_liste(_objet(('nom', 'type'), nom=_s('ex. distance_km'), type=_s('', TYPES),
                              obligatoire={'type': 'boolean'}, valeurs=_liste(_s(), 'type choix seulement'))),
         relations=_liste(_objet(('nom', 'vers'), nom=_s('ex. gare_depart'), vers=_s('Modèle visé'),
                                 genre=_s('', RELATIONS))))))),
    ('ecrire_api', "Crée les routes d'API de modèles existants (une API complète si operations est absent).",
     _objet(('modeles',), modeles=_liste(_s('Nom du modèle')), operations=_liste(_s('', OPERATIONS_API)))),
    ('ecrire_action_api', "Crée une route d'API particulière (calcul, recherche, import…).",
     _objet(('modele', 'methode', 'chemin', 'description'), modele=_s('Modèle concerné'),
            methode=_s('', ('GET', 'POST')), chemin=_s('ex. /api/randonnees/combiner/'), description=_s())),
    ('ecrire_pages', "Crée ou complète des pages de l'interface.",
     _objet(('pages',), pages=_liste(_objet(
         ('nom', 'route', 'contenus'), nom=_s(), route=_s('ex. /randonnees'), disposition=_s('', DISPOSITIONS),
         contenus=_liste(_objet(('genre',), genre=_s('', COMPOSANTS), titre=_s(), modele=_s('Modèle affiché'),
                                champs=_liste(_s()))))))),
    ('ecrire_regles', 'Crée ou modifie des règles métier (ce que l’application doit garantir).',
     _objet(('regles',), regles=_liste(_objet(('titre', 'description'), titre=_s(), description=_s(),
                                              modele=_s('Modèle concerné'))))),
    ('ecrire_connexions', 'Déclare services externes (sites, API, autres applications du lab) et tâches de fond.',
     _objet((), services_externes=_liste(_objet(('nom', 'usage'), nom=_s(), usage=_s())),
            taches=_liste(_objet(('nom', 'description'), nom=_s(), description=_s(),
                                 toutes_les_heures={'type': 'integer', 'description': '0 : lancée à la demande'})))),
    ('renommer', 'Renomme un élément existant.',
     _objet(('genre', 'nom', 'nouveau_nom'), genre=_s('', GENRES), nom=_s(), nouveau_nom=_s(),
            dans=_s('champ, relation : son modèle'))),
    ('supprimer', 'Supprime des éléments, seulement si l’utilisateur le demande.',
     _objet(('elements',), elements=_liste(_objet(
         ('genre', 'nom'), genre=_s('', GENRES), nom=_s('route_api : « GET /api/x/ »'),
         dans=_s('champ, relation : son modèle'))))),
    ('repondre', 'Parle à l’utilisateur et termine le tour. Toujours en dernier.',
     _objet(('message',), message=_s('Une à trois phrases'),
            choix=_liste(_s(), 'Réponses proposées à ta question (2 à 6), sinon vide'))),
]
NOMS = {n for n, _d, _p in OUTILS}


def declarer() -> list[dict]:
    return [{'type': 'function', 'function': {'name': n, 'description': d, 'parameters': p}} for n, d, p in OUTILS]


# ── Noms ──────────────────────────────────────────────────────────────────────

def _t(v) -> str:
    return re.sub(r'\s+', ' ', v).strip() if isinstance(v, str) else ''


def _l(v) -> list:
    return v if isinstance(v, list) else []


def _d(v) -> list:
    return [x for x in _l(v) if isinstance(x, dict)]


def _ascii(v) -> str:
    v = _t(v).replace('œ', 'oe').replace('Œ', 'Oe').replace('æ', 'ae')
    return unicodedata.normalize('NFKD', v).encode('ascii', 'ignore').decode()


def pascal(v) -> str:
    return ''.join(m[:1].upper() + m[1:] for m in re.split(r'[^A-Za-z0-9]+', _ascii(v)) if m)[:60]


def snake(v) -> str:
    v = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', _ascii(v))
    v = re.sub(r'[^a-z0-9]+', '_', v.lower()).strip('_')[:60].strip('_')
    return f'c_{v}' if v[:1].isdigit() else v


def slug(v) -> str:
    v = re.sub(r'[^a-z0-9]+', '-', _ascii(v).lower()).strip('-')
    return re.sub(r'^[0-9-]+', '', v)[:40].strip('-')


def _plat(v) -> str:
    """Clé de comparaison : sans accent, casse, séparateur ni pluriel."""
    return re.sub(r'[^a-z0-9]', '', _ascii(v).lower()).rstrip('sx')


def _trouver(nom, connus):
    """Le nom exact déjà présent que `nom` désigne, ou None."""
    if not isinstance(nom, str):
        return None
    if nom in connus:
        return nom
    return next((c for c in connus if _plat(c) == _plat(nom)), None) if _plat(nom) else None


def _pluriel(modele) -> str:
    base = snake(modele).replace('_', '-')
    return base if base.endswith(('s', 'x', 'z')) else base + 's'


# ── Le tour ───────────────────────────────────────────────────────────────────

_PRETEND = re.compile(
    r"\b(j['’]ai|a été|ont été|est maintenant|sont maintenant|je (vais|propose|corrige|crée|cree)|proposition|"
    r"voulez-vous|souhaitez-vous|est-ce (correct|ok|bon)|validez|confirmez|d['’]accord)\b", re.I)
_DEMANDE = re.compile(
    r"\b(cré|cree|ajout|fai[st]|met|nomme|appel|renomm|supprim|retir|modifi|chang|corrig|appliqu|utilis|génér|gener|"
    r"construi|continu|veux|voudrais|aimerais|oui|ok|vas-y|accept|valid|d['’]accord)", re.I)

_RAPPEL = ("Rien n'a été écrit dans la spécification pendant ce tour. Si le message de l'utilisateur appelle une "
           "modification, fais-la MAINTENANT avec les outils d'écriture, puis rappelle repondre. Sinon, rappelle "
           "repondre sans prétendre avoir modifié quoi que ce soit et sans demander de validation.")
RIEN_FAIT = "\n\nAucune modification n'a été faite pendant ce message."


class EtatDirect(outils.EtatDuTour):
    """L'état d'un tour en mode direct : mêmes contrôles, mais des outils par intention."""

    NOMS = NOMS
    MAX_LOT = MAX_OPERATIONS

    def __init__(self, spec: dict, messages=()):
        super().__init__(spec)
        utilisateur = [m['content'] for m in messages if m.get('role') == 'user']
        self.dernier = utilisateur[-1] if utilisateur else ''
        self.mots = {slug(m) for texte in utilisateur for m in re.findall(r'[\w-]+', texte)}
        self.relations_en_attente = []        # (modèle, nom, visé, genre) : visé pas encore créé
        self.reponse = None
        self.rappele = False
        self.echec_du_lot = False             # un appel d'écriture du même message a échoué

    # ── Accès à l'état courant ────────────────────────────────────────────────

    def _modeles(self) -> dict:
        return {m['name']: m for m in _d(self.etat.get('data_models')) if m.get('name')}

    def _groupes(self) -> dict:
        return {g['name']: g for g in _d(self.etat.get('endpoint_groups')) if g.get('name')}

    def _poser(self, operations, notes=()):
        """Essaie les opérations ; rend le résultat, complété des remarques de traduction."""
        notes = [n for n in notes if n]
        if not operations:
            self.echecs_consecutifs += 1
            self.erreurs = notes or ['appel vide']
            return outils.compact({'error': 'rien_a_ecrire', 'detail': self.erreurs}), True
        texte, erreur = self._proposer_operations({'operations': operations})
        if notes:
            texte = texte[:-1] + ',"remarques":' + outils.compact(notes) + '}'
        return texte, erreur

    def executer(self, nom, entree):
        try:
            texte, erreur = super().executer(nom, entree)
        except (TypeError, ValueError, AttributeError, KeyError):
            # Forme imprévue malgré le schéma : rendue au modèle, jamais un tour perdu.
            self.echecs_consecutifs += 1
            texte, erreur = outils.compact({'error': 'arguments', 'detail': 'Arguments de forme inattendue.'}), True
        if nom != 'repondre' and erreur:
            self.echec_du_lot = True
        return texte, erreur

    # ── Outils d'écriture ─────────────────────────────────────────────────────

    def _definir_application(self, e):
        data, ops, notes = {}, [], []
        titre, projet = _t(e.get('titre'))[:200], slug(e.get('nom_de_projet'))
        if titre:
            data['name'] = titre
        if not projet and titre and not self.etat.get('project_name'):
            projet = slug(titre)
        if projet:
            refus = conformite.erreur_nom_de_projet(projet)
            if refus:
                notes.append(f'nom_de_projet « {projet} » écarté : {refus}')
            else:
                data['project_name'] = projet
        if _t(e.get('description')):
            data['description'] = e['description'].strip()
        if isinstance(e.get('envoie_des_emails'), bool):
            data['uses_email'] = e['envoie_des_emails']
        if data:
            ops.append({'op': 'upsert', 'cible': {'type': 'meta'}, 'data': data})
        for g in dict.fromkeys(slug(g) for g in _l(e.get('groupes'))):
            if g and g in self.mots:
                ops.append({'op': 'upsert', 'cible': {'type': 'groupe_requis', 'nom': g}})
            elif g:
                notes.append(f"groupe « {g} » écarté : l'utilisateur ne l'a pas nommé ; demande-lui quel groupe a accès.")
        return self._poser(ops, notes)

    def _ecrire_modeles(self, e):
        ops, notes, integrations = [], [], set()
        connus = self._modeles()
        voulus = []
        for m in _d(e.get('modeles')):
            nom = _trouver(m.get('nom'), connus) or pascal(m.get('nom'))
            if not nom or nom[0].isdigit():
                notes.append(f"modèle « {_t(m.get('nom'))} » écarté : nom inutilisable.")
            elif nom not in connus and _plat(nom) in {_plat(c) for c in _COMPTES}:
                notes.append(f'modèle « {nom} » écarté : les comptes existent déjà dans le lab.')
            else:
                voulus.append((nom, m))
        noms = list(connus) + [n for n, _m in voulus]
        for nom, m in voulus:
            data = {}
            if _t(m.get('description')):
                data['description'] = _t(m['description'])
            acces = ACCES.get(m.get('acces'))
            if acces or nom not in connus:
                data['access'] = dict(acces or ACCES['proprietaire'])
            champs, relations = {}, {}
            for f in _d(m.get('champs')):
                self._champ(nom, f, noms, champs, relations, notes)
            for r in _d(m.get('relations')):
                self._relation(nom, r.get('nom'), r.get('vers'), r.get('genre'), noms, relations, notes)
            for cle in set(champs) & set(relations):
                del champs[cle]                 # la relation porte déjà cette donnée
            if champs:
                data['fields'] = list(champs.values())
            if relations:
                data['relationships'] = list(relations.values())
            types = {f['type'] for f in champs.values()}
            integrations |= ({'postgis'} if types & {'geo_point', 'geometry'} else set())
            integrations |= ({'storage'} if 'storage_file' in types else set())
            ops.append({'op': 'upsert', 'cible': {'type': 'modele', 'nom': nom}, 'data': data})
        # Relations laissées en attente par un appel précédent : leur modèle visé existe peut-être enfin.
        reste = []
        for modele, rel, vise, genre in self.relations_en_attente:
            cible = _trouver(vise, noms)
            if cible and modele in noms:
                ops.append({'op': 'upsert', 'cible': {'type': 'relation', 'modele': modele, 'nom': rel},
                            'data': self._data_relation(cible, genre)})
            elif (modele, rel, vise, genre) not in reste:
                reste.append((modele, rel, vise, genre))
        self.relations_en_attente = reste
        for modele, rel, vise, _g in reste:
            notes.append(f'relation {modele}.{rel} en attente : crée le modèle « {pascal(vise)} » avec ecrire_modeles.')
        deja = {i.get('type') for i in _d(self.etat.get('integrations'))}
        for i in sorted(integrations - deja):
            ops.append({'op': 'upsert', 'cible': {'type': 'integration', 'nom': i},
                        'data': {'mode': 'user_token'} if i == 'storage' else {}})
        return self._poser(ops, notes)

    def _champ(self, modele, f, noms, champs, relations, notes):
        nom, brut = snake(f.get('nom')), _t(f.get('type'))
        if not nom or nom in ('id', 'owner_email', 'created_at', 'updated_at'):
            return                              # posés par le gabarit
        genre = TYPES.get(brut) or (brut if brut in conformite.TYPES_DE_CHAMP else None)
        if genre is None:
            vise = _trouver(brut, noms)
            if vise:                            # un modèle donné comme type : c'est une relation
                self._relation(modele, nom, vise, None, noms, relations, notes)
                return
            genre = controle._proche(brut, conformite.TYPES_DE_CHAMP) or 'string'
        champ = {'name': nom, 'type': genre}
        if isinstance(f.get('obligatoire'), bool):
            champ['required'] = f['obligatoire']
        if genre == 'enum':
            valeurs = [v for v in dict.fromkeys(_t(v) for v in _l(f.get('valeurs'))) if v]
            if valeurs:
                champ['values'] = valeurs
            else:
                champ['type'] = 'string'
                notes.append(f'{modele}.{nom} : choix sans valeurs, posé en texte ; renvoie-le avec ses valeurs.')
        champs[nom] = champ

    @staticmethod
    def _data_relation(vise, genre):
        genre = RELATIONS.get(genre, 'FK')
        return {'rel_type': genre, 'to_model': vise, **({} if genre == 'M2M' else {'on_delete': 'CASCADE'})}

    def _relation(self, modele, nom, vise, genre, noms, relations, notes):
        nom = snake(nom) or snake(vise)
        if not nom or not _t(vise):
            return
        if _plat(vise) in {_plat(c) for c in _COMPTES} and not _trouver(vise, noms):
            return                              # l'utilisateur courant : porté par l'accès du modèle
        cible = _trouver(vise, noms)
        if cible is None:
            self.relations_en_attente.append((modele, nom, _t(vise), genre))
            return
        relations[nom] = {'name': nom, **self._data_relation(cible, genre)}

    def _ecrire_api(self, e):
        ops, notes = [], []
        for brut in _l(e.get('modeles')):
            modele = _trouver(brut, self._modeles())
            if modele is None:
                notes.append(f"modèle « {_t(brut)} » inconnu : crée-le d'abord avec ecrire_modeles.")
                continue
            voulues = [o for o in _l(e.get('operations')) if o in OPERATIONS_API] or list(OPERATIONS_API)
            ops += self._groupe_et_service(modele)
            for o in dict.fromkeys(voulues):
                methode, detail, genre = OPERATIONS_API[o]
                chemin = f'/api/{_pluriel(modele)}/' + ('{id}/' if detail else '')
                ops.append({'op': 'upsert', 'cible': {'type': 'endpoint', 'groupe': modele, 'nom': f'{methode} {chemin}'},
                            'data': {'operation': genre, 'linked_model_name': modele}})
        return self._poser(ops, notes)

    def _groupe_et_service(self, modele) -> list:
        ops = []
        if modele not in self._groupes():
            ops.append({'op': 'upsert', 'cible': {'type': 'groupe_endpoints', 'nom': modele}, 'data': {}})
        if f'{modele}Service' not in {s.get('name') for s in _d(self.etat.get('services'))}:
            ops.append({'op': 'upsert', 'cible': {'type': 'service', 'nom': f'{modele}Service'},
                        'data': {'endpoint_group_names': [modele]}})
        return ops

    def _ecrire_action_api(self, e):
        modele = _trouver(e.get('modele'), self._modeles())
        if modele is None:
            return self._poser([], [f"modèle « {_t(e.get('modele'))} » inconnu : crée-le d'abord avec ecrire_modeles."])
        chemin = '/' + _ascii(e.get('chemin')).replace(' ', '-').strip('/') + '/'
        if not chemin.startswith('/api/'):
            chemin = '/api' + chemin
        methode = e.get('methode') if e.get('methode') in controle.METHODES else 'POST'
        return self._poser(self._groupe_et_service(modele) + [
            {'op': 'upsert', 'cible': {'type': 'endpoint', 'groupe': modele, 'nom': f'{methode} {chemin}'},
             'data': {'operation': 'custom', 'linked_model_name': modele, 'description': _t(e.get('description'))}}])

    def _ecrire_pages(self, e):
        ops, notes = [], []
        modeles = self._modeles()
        # Noms (et non ids) des services et modèles liés : la forme lue par l'IA.
        existantes = {p['name']: p for p in patching._vers_noms(self.etat)['pages']}
        services = {s.get('name') for s in _d(self.etat.get('services'))}
        for p in _d(e.get('pages')):
            nom = _trouver(p.get('nom'), existantes) or _t(p.get('nom'))[:100]
            if not nom:
                continue
            avant = existantes.get(nom, {})
            composants = [{k: v for k, v in c.items() if k in controle.COMPOSANT and v not in (None, '', [], {})}
                          for c in _d(avant.get('components'))]
            utiles = list(_l(avant.get('service_names')))
            for c in _d(p.get('contenus')):
                composant = {'type': COMPOSANTS.get(c.get('genre'), 'custom')}
                if _t(c.get('titre')):
                    composant['label'] = _t(c['titre'])
                modele = _trouver(c.get('modele'), modeles) if _t(c.get('modele')) else None
                if modele:
                    composant['linked_model'] = modele
                    if f'{modele}Service' in services:
                        utiles.append(f'{modele}Service')
                elif _t(c.get('modele')):
                    notes.append(f"page « {nom} » : modèle « {_t(c['modele'])} » inconnu, contenu posé sans modèle.")
                champs = [x for x in dict.fromkeys(snake(x) for x in _l(c.get('champs'))) if x]
                if champs:
                    composant['fields'] = champs
                cle = (composant['type'], composant.get('linked_model'))
                composants = [x for x in composants if (x.get('type'), x.get('linked_model')) != cle] + [composant]
            route = '/' + re.sub(r'\s+', '-', _ascii(p.get('route')).lower()).strip('/')
            data = {'components': composants, 'service_names': list(dict.fromkeys(utiles))}
            if _t(p.get('route')) or not avant:
                data['route'] = route if _t(p.get('route')) else '/' + slug(nom)
            if p.get('disposition') in DISPOSITIONS or not avant:
                data['layout'] = DISPOSITIONS.get(p.get('disposition'), 'mixed')
            ops.append({'op': 'upsert', 'cible': {'type': 'page', 'nom': nom}, 'data': data})
        return self._poser(ops, notes)

    def _ecrire_regles(self, e):
        ops = []
        for r in _d(e.get('regles')):
            titre = _t(r.get('titre'))[:200]
            if not titre:
                continue
            data = {'description': _t(r.get('description'))}
            modele = _trouver(r.get('modele'), self._modeles()) if _t(r.get('modele')) else None
            if modele:
                data['applies_to'] = modele
            ops.append({'op': 'upsert', 'cible': {'type': 'regle', 'nom': titre}, 'data': data})
        return self._poser(ops)

    def _ecrire_connexions(self, e):
        ops = []
        for x in _d(e.get('services_externes')):
            if _t(x.get('nom')):
                ops.append({'op': 'upsert', 'cible': {'type': 'api_externe', 'nom': _t(x['nom'])[:80]},
                            'data': {'purpose': _t(x.get('usage')), 'auth': 'none', 'called_from': 'backend'}})
        for x in _d(e.get('taches')):
            heures = x.get('toutes_les_heures')
            periodique = isinstance(heures, int) and not isinstance(heures, bool) and heures > 0
            if _t(x.get('nom')):
                ops.append({'op': 'upsert', 'cible': {'type': 'job', 'nom': _t(x['nom'])[:80]},
                            'data': {'description': _t(x.get('description')), 'kind': 'scheduled' if periodique else 'async',
                                     **({'trigger': f'every:{heures}h'} if periodique else {})}})
        return self._poser(ops)

    # ── Renommer, supprimer ───────────────────────────────────────────────────

    def _cible(self, genre, nom, dans):
        """La cible I2 d'un élément existant désigné de façon approximative."""
        t = GENRES.get(genre)
        if t is None:
            return None
        modeles = self._modeles()
        if t == 'modele':
            return {'type': t, 'nom': _trouver(nom, modeles) or _t(nom)}
        if t in ('champ', 'relation'):
            modele = _trouver(dans, modeles)
            if modele is None:
                return None
            m = modeles[modele]
            for type_, liste in (('champ', 'fields'), ('relation', 'relationships')):
                trouve = _trouver(nom, [x.get('name') for x in _d(m.get(liste))])
                if trouve:
                    return {'type': type_, 'modele': modele, 'nom': trouve}
            return {'type': t, 'modele': modele, 'nom': snake(nom)}
        if t == 'endpoint':
            morceaux = _t(nom).split(' ', 1)
            for g in self._groupes().values():
                for x in _d(g.get('endpoints')):
                    if [x.get('method'), str(x.get('path')).strip('/')] == [morceaux[0].upper(), morceaux[-1].strip('/')]:
                        return {'type': t, 'groupe': g['name'], 'nom': f"{x['method']} {x['path']}"}
            return None
        liste, cle = {'page': ('pages', 'name'), 'regle': ('business_rules', 'title'), 'job': ('jobs', 'name'),
                      'api_externe': ('external_apis', 'name')}.get(t, (None, None))
        connus = ([x.get(cle) for x in _d(self.etat.get(liste))] if liste else _l(self.etat.get('required_groups')))
        return {'type': t, 'nom': _trouver(nom, [c for c in connus if isinstance(c, str)]) or _t(nom)}

    def _renommer(self, e):
        cible = self._cible(e.get('genre'), e.get('nom'), e.get('dans'))
        if cible is None:
            return self._poser([], [f"« {_t(e.get('nom'))} » introuvable."])
        normer = {'modele': pascal, 'champ': snake, 'relation': snake}.get(cible['type'], _t)
        return self._poser([{'op': 'rename', 'cible': cible, 'nouveau_nom': normer(e.get('nouveau_nom'))}])

    def _supprimer(self, e):
        ops, notes = [], []
        for x in _d(e.get('elements')):
            cible = self._cible(x.get('genre'), x.get('nom'), x.get('dans'))
            if cible is None:
                notes.append(f"« {_t(x.get('nom'))} » introuvable.")
            else:
                ops.append({'op': 'remove', 'cible': cible})
        return self._poser(ops, notes)

    # ── Répondre ──────────────────────────────────────────────────────────────

    def _repondre(self, e):
        message = e.get('message').strip() if isinstance(e.get('message'), str) else ''
        if self.echec_du_lot:
            self.echec_du_lot = False
            return outils.compact({'error': 'erreur_a_corriger',
                                   'detail': 'Un outil vient de signaler une erreur : corrige-la, puis rappelle repondre.'}), True
        if not message:
            return outils.compact({'error': 'message', 'detail': 'message : une phrase est attendue.'}), True
        if not self.operations and not self.rappele and (
                _PRETEND.search(message) or (_DEMANDE.search(self.dernier) and not self.dernier.rstrip().endswith('?'))):
            self.rappele = True
            return outils.compact({'error': 'rien_ecrit', 'detail': _RAPPEL}), True
        if not self.operations and _PRETEND.search(message):
            message += RIEN_FAIT
        self.reponse = message
        options = [o for o in dict.fromkeys(_t(o) for o in _l(e.get('choix'))) if o][:6]
        if len(options) >= 2:
            self.choix = {'question': '', 'multiple': False, 'items': options}
        return outils.compact({'ok': True}), False

    def proposition(self, base_version):
        p = super().proposition(base_version)
        if p is not None:
            if p['operations']:
                p['erreurs'] = []       # corrigées ou écartées dans le tour ; le reste s'applique
            p['auto'] = bool(p['operations']) and not p['resume'].get('destructive')
        return p


# ── Historique ────────────────────────────────────────────────────────────────

def alleger(messages: list[dict]) -> list[dict]:
    """Les derniers messages, ceux de l'assistant raccourcis : la spécification fait mémoire, et un petit
    modèle imite ses longues réponses passées."""
    sortie = []
    for i, m in enumerate(messages):
        contenu = m['content']
        if m['role'] == 'assistant':
            contenu = re.sub(r'```.*?(```|$)', '', contenu, flags=re.S).strip()
            if len(contenu) > HISTORIQUE_CARACTERES:
                contenu = contenu[:HISTORIQUE_CARACTERES].rstrip() + '…'
            contenu = contenu or '…'
        # Le tout premier message (la description du besoin) reste toujours.
        if i == 0 or i >= len(messages) - HISTORIQUE_MESSAGES:
            sortie.append({'role': m['role'], 'content': contenu})
    return sortie


def bloc_variable(index: str, blocages=None) -> str:
    lignes = [l for l in index.split('\n') if not l.endswith(': aucun')]
    texte = '## État actuel de la spécification\n' + '\n'.join(lignes)
    if blocages:
        texte += '\n\n## Il manque encore\n' + '\n'.join(f'- {b}' for b in blocages)
    return texte


def cout() -> int:
    """Jetons du bloc fixe (règles et outils), pour les tests."""
    import json
    return budget.estimer_jetons(REGLES) + budget.estimer_jetons(json.dumps(declarer(), ensure_ascii=False))
