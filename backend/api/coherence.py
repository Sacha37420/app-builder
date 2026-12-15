"""Cohérence croisée d'une spécification (App Builder v3, étape 1).

`conformite.blocages` dit si le lab saurait créer l'app ; ce module dit si les
parties de la spec se contredisent : une règle d'accès sans route qui la sert,
un cycle de vie dont le champ n'a pas les mêmes valeurs, une contrainte sur un
champ absent, une route citée qui n'existe pas… Une IA qui code un lot à partir
d'une spec incohérente doit trancher seule ; c'est ce qu'on veut lui éviter.

Tout ici est un **avertissement** (décision D7 de `chantiers/app-builder-v3` :
une spec déjà « prête » le reste). Chaque entrée a la forme des avertissements
de `conformite` : `{code, message, element}`, et le message dit ce qui serait
juste, pas seulement ce qui ne va pas.

Codes (liste fermée, tenue par `CODES`) — voir `CODES` plus bas.

Lecture seule, sans base ni réseau, sur la spec sérialisée.
"""
import json
import re
from collections import defaultdict

CODES = (
    'route_double',                 # même méthode et même chemin déclarés deux fois
    'reference_non_resolue',        # route, tâche, relation, modèle ou état cité mais absent
    'acces_champ_absent',           # `access` cite un champ masqué absent du modèle
    'portee_sans_champ',            # portée `parent` sans relation suivie
    'acces_sans_route',             # `access` autorise une action qu'aucune route ne sert
    'route_sans_acces',             # route CRUD d'un modèle dont `access` ne règle pas l'action
    'route_plus_large_que_acces',   # action réservée à des groupes, route sans `required_roles`
    'etat_incoherent',              # cycle de vie et champ d'état en désaccord
    'etat_inatteignable',           # valeur ni initiale ni cible d'une transition
    'statut_hors_transition',       # une route de modification accepte le champ d'état
    'contrainte_champ_absent',      # contrainte sur un champ absent du modèle
    'contrainte_valeur_hors_enum',  # condition de contrainte qui compare à une valeur hors de l'énumération
    'defaut_hors_enum',             # défaut d'une énumération hors de ses valeurs
    'defaut_litteral_python',       # 'True' / 'False' au lieu de true / false
    'defaut_json_invalide',         # défaut d'un champ json qui n'est pas du JSON
    'reponse_non_ecrite',           # route sans `response_schema` (regroupé par groupe d'endpoints)
    'schema_crud_hors_modele',      # route CRUD dont le schéma porte une clé absente du modèle
    'crud_sans_modele',             # opération CRUD sans modèle lié
    'page_champ_hors_modele',       # composant qui affiche un champ absent de son modèle
    'page_route_double',            # deux pages sur la même route
)

_ROUTE = re.compile(r'\b(GET|POST|PUT|PATCH|DELETE)\s+(/[^\s,;)»"\'`]*)')
_CRUD = ('list', 'retrieve', 'create', 'update', 'partial_update', 'delete')
# Clés qu'une route CRUD peut porter sans qu'elles soient des champs déclarés.
_CLES_IMPLICITES = {'id', 'created_at', 'updated_at', 'results', 'count', 'next', 'previous'}
# Champ propriétaire posé par le gabarit quand `access.owner_field` ne dit rien.
_PROPRIETAIRE_DEFAUT = 'owner_email'
_MOTS_SQL = {'and', 'or', 'not', 'null', 'is', 'true', 'false', 'none', 'in', 'like', 'between'}


def _liste(v):
    return v if isinstance(v, list) else []


def _dicts(v):
    return [x for x in _liste(v) if isinstance(x, dict)]


def _objet(v):
    return v if isinstance(v, dict) else {}


def _norm(chemin: str) -> str:
    """Chemin comparable : sans requête, paramètres anonymes, barre finale."""
    chemin = chemin.split('?')[0].rstrip('.')
    chemin = re.sub(r'\{[^}]*\}', '{}', chemin)
    return chemin if chemin.endswith('/') else chemin + '/'


def _route(e: dict) -> str:
    return f"{e.get('method')} {e.get('path')}"


def _apercu(elements, n=4) -> str:
    return ', '.join(elements[:n]) + (f' et {len(elements) - n} autre(s)' if len(elements) > n else '')


def avertissements(spec: dict) -> list[dict]:
    from . import patching  # import tardif : patching importe les sérialiseurs, qui importent conformite
    etat = patching._vers_noms(spec)
    resultat = []

    def averti(code, message, element):
        resultat.append({'code': code, 'message': message, 'element': element})

    modeles = {m.get('name'): m for m in _dicts(etat.get('data_models')) if isinstance(m.get('name'), str)}
    jobs = {j.get('name') for j in _dicts(etat.get('jobs'))}
    groupes_ep = [(g.get('name'), _dicts(g.get('endpoints'))) for g in _dicts(etat.get('endpoint_groups'))]
    eps = [e for _, l in groupes_ep for e in l]

    # ── Routes ────────────────────────────────────────────────────────────────
    routes = defaultdict(list)
    for e in eps:
        if isinstance(e.get('path'), str) and e['path']:
            routes[(str(e.get('method')).upper(), _norm(e['path']))].append(e)
    for (m, p), l in routes.items():
        if len(l) > 1:
            averti('route_double', f'{m} {p} est déclarée {len(l)} fois : gardez-en une, les autres seraient '
                   'servies au hasard.', f'{m} {p}')

    def resout(ref: str):
        """`None` si la référence (« MÉTHODE /chemin » ou « job:nom ») tient, sinon la raison."""
        ref = ref.strip()
        if ref.startswith('job:'):
            return None if ref[4:] in jobs else f'la tâche « {ref[4:]} » est absente des tâches de fond'
        mo = _ROUTE.match(ref)
        if not mo:
            return None  # texte libre : on ne devine pas
        cle = (mo.group(1), _norm(mo.group(2)))
        if cle in routes:
            return None
        for (m2, p2) in routes:  # une valeur à la place d'un paramètre : /api/exports/rdv/ ≈ /api/exports/{}/
            if m2 == cle[0] and re.fullmatch(re.escape(p2).replace(r'\{\}', '[^/]+'), cle[1]):
                return None
        return f'la route {cle[0]} {cle[1]} n\'est déclarée dans aucun groupe d\'endpoints'

    # Références déjà connues du patch (accès, états, tâches, règles) : refusées quand un patch les
    # introduit, mais une spec plus ancienne peut encore en porter.
    for phrase in sorted(patching._references_v2(etat)):
        averti('reference_non_resolue', phrase[:1].upper() + phrase[1:] + '.', None)

    # ── Modèles ───────────────────────────────────────────────────────────────
    for n, m in modeles.items():
        acces, etats = _objet(m.get('access')), _objet(m.get('states'))
        champs_decl = {f.get('name'): f for f in _dicts(m.get('fields'))}
        relations = {r.get('name') for r in _dicts(m.get('relationships'))}
        proprietaire = acces.get('owner_field') or (_PROPRIETAIRE_DEFAUT if acces.get('scope') in ('owner', 'shared', None) else None)
        champs = set(champs_decl) | relations | {'id'} | ({proprietaire} if proprietaire else set())

        for h in _dicts(acces.get('hidden_fields')):
            if h.get('field') not in champs:
                averti('acces_champ_absent', f"L'accès du modèle « {n} » masque le champ « {h.get('field')} », "
                       'absent du modèle : ajoutez le champ ou retirez la ligne.', n)
        if acces.get('scope') == 'parent' and not acces.get('parent'):
            averti('portee_sans_champ', f"Le modèle « {n} » a la portée `parent` sans dire quelle relation suivre "
                   '(`access.parent`).', n)

        # Accès déclaré ↔ routes servies
        if acces and m.get('kind') != 'singleton':
            qui = defaultdict(set)
            for r in _dicts(acces.get('rules')):
                qui[r.get('action')].update(w for w in _liste(r.get('who')) if isinstance(w, str))
            ops = defaultdict(list)
            for e in eps:
                if e.get('linked_model_name') == n:
                    ops[e.get('operation')].append(e)
            for action, op_l in (('read', ('list', 'retrieve')), ('create', ('create',)),
                                 ('update', ('update', 'partial_update')), ('delete', ('delete',))):
                servies = [e for o in op_l for e in ops[o]]
                if qui.get(action) and not servies:
                    averti('acces_sans_route', f"L'accès du modèle « {n} » autorise « {action} » "
                           f"({', '.join(sorted(qui[action]))}) mais aucune route {'/'.join(op_l)} liée à ce modèle "
                           "ne le sert : déclarez la route, ou retirez la règle si l'action passe par une autre route "
                           '(dites laquelle dans sa description).', n)
                if servies and action not in qui:
                    for e in servies:
                        averti('route_sans_acces', f'{_route(e)} ({e.get("operation")} de « {n} ») n\'a pas de règle '
                               f"d'accès « {action} » : ajoutez qui peut le faire dans `access.rules`.", _route(e))
                groupes = {w[6:] for w in qui.get(action, ()) if w.startswith('group:')}
                if groupes and len(groupes) == len(qui[action]):
                    for e in servies:
                        if not groupes & set(_liste(e.get('required_roles'))):
                            averti('route_plus_large_que_acces', f'{_route(e)} : l\'accès « {action} » de « {n} » est '
                                   f'réservé à {", ".join(sorted(groupes))}, mais la route n\'exige aucun de ces '
                                   'groupes (`required_roles`).', _route(e))

        # Cycle de vie
        if etats:
            valeurs = [v for v in _liste(etats.get('values')) if isinstance(v, str)]
            champ = champs_decl.get(etats.get('field'))
            if champ is None:
                averti('etat_incoherent', f"Le cycle de vie de « {n} » porte sur le champ « {etats.get('field')} », "
                       'absent du modèle : déclarez-le en `enum` avec les mêmes valeurs.', n)
            elif champ.get('type') != 'enum' or set(_liste(champ.get('values'))) != set(valeurs):
                averti('etat_incoherent', f"Le champ « {n}.{champ.get('name')} » ({champ.get('type')}, valeurs "
                       f"{_liste(champ.get('values'))}) ne correspond pas au cycle de vie ({valeurs}) : le champ "
                       "d'état est une `enum` aux mêmes valeurs.", f"{n}.{champ.get('name')}")
            elif champ.get('default') not in (None, '') and etats.get('initial') and champ['default'] != etats['initial']:
                averti('etat_incoherent', f"Le champ « {n}.{champ.get('name')} » a pour défaut « {champ['default']} » "
                       f"mais le cycle de vie commence à « {etats['initial']} » : mettez les deux d'accord.",
                       f"{n}.{champ.get('name')}")
            atteints = {etats.get('initial')}
            for t in _dicts(etats.get('transitions')):
                atteints.add(t.get('to'))
                if isinstance(t.get('action'), str) and t['action'].strip():
                    raison = resout(t['action'])
                    if raison:
                        averti('reference_non_resolue', f"La transition de « {n} » vers « {t.get('to')} » passe par "
                               f'« {t["action"]} » : {raison}.', n)
                for se in _liste(t.get('side_effects')):
                    cible = se.split(':')[0] if isinstance(se, str) else ''
                    if cible[:1].isupper() and cible not in modeles:
                        averti('reference_non_resolue', f"La transition de « {n} » vers « {t.get('to')} » a l'effet "
                               f'« {se} » sur le modèle « {cible} », absent de la spec.', n)
            for v in [v for v in valeurs if v not in atteints]:
                averti('etat_inatteignable', f"L'état « {v} » de « {n} » n'est ni l'état initial ni la cible d'une "
                       'transition : ajoutez la transition qui y mène, ou retirez la valeur.', n)
            for e in eps:
                if e.get('linked_model_name') == n and e.get('operation') in ('update', 'partial_update') \
                        and etats.get('field') in _objet(e.get('request_schema')):
                    averti('statut_hors_transition', f"{_route(e)} accepte « {etats.get('field')} » : l'état de « {n} » "
                           'changerait sans passer par une transition. Retirez-le du schéma de la requête.', _route(e))

        # Contraintes
        enums = {k: _liste(f.get('values')) for k, f in champs_decl.items() if f.get('type') == 'enum'}
        for k in _dicts(m.get('constraints')):
            nom_k = f"{n}.{k.get('name')}"
            for f in _liste(k.get('fields')):
                if f not in champs:
                    averti('contrainte_champ_absent', f"La contrainte « {nom_k} » porte sur « {f} », absent du modèle.", nom_k)
            cond = k.get('condition') if isinstance(k.get('condition'), str) else ''
            if cond:  # `check`, ou `unique` partielle
                for champ_c, lit in re.findall(r"([a-z_][a-z0-9_]*)\s*(?:=|<>|!=)\s*'([^']*)'", cond):
                    if champ_c in enums and lit not in enums[champ_c]:
                        averti('contrainte_valeur_hors_enum', f"La contrainte « {nom_k} » compare « {champ_c} » à "
                               f"« {lit} », qui n'est pas une de ses valeurs ({', '.join(map(str, enums[champ_c]))}).", nom_k)
                cites = set(re.findall(r'[a-z_][a-z0-9_]*', re.sub(r"'[^']*'", '', cond).lower())) - _MOTS_SQL
                absents = sorted(c for c in cites - champs - set(_liste(k.get('fields'))) if not c.isdigit())
                if absents:
                    averti('contrainte_champ_absent', f"La condition de « {nom_k} » cite {', '.join(absents)}, "
                           'absent(s) du modèle.', nom_k)

        # Défauts
        for f in champs_decl.values():
            d, cle = f.get('default'), f"{n}.{f.get('name')}"
            if f.get('type') == 'enum' and d not in (None, '') and d not in _liste(f.get('values')):
                averti('defaut_hors_enum', f"Le défaut « {d} » de « {cle} » n'est pas une de ses valeurs "
                       f"({', '.join(map(str, _liste(f.get('values'))))}).", cle)
            if f.get('type') == 'bool' and d in ('True', 'False'):
                averti('defaut_litteral_python', f"Le défaut de « {cle} » est le texte « {d} » : écrivez "
                       f'{str(d).lower()} (booléen JSON).', cle)
            if f.get('type') == 'json' and isinstance(d, str) and d.strip():
                try:
                    json.loads(d)
                except ValueError:
                    averti('defaut_json_invalide', f"Le défaut de « {cle} » n'est pas du JSON ({d[:60]}) : guillemets "
                           'doubles, true/false/null en minuscules.', cle)

    # ── Endpoints ─────────────────────────────────────────────────────────────
    for nom_g, l in groupes_ep:
        sans = [_route(e) for e in l if e.get('response_schema') in (None, {}, '') and e.get('method') != 'DELETE']
        if sans:
            averti('reponse_non_ecrite', f"Groupe « {nom_g} » : {len(sans)} route(s) sans réponse décrite "
                   f'(`response_schema`) — {_apercu(sans)}. Sans elle, le frontend devine la forme des données.', nom_g)
    for e in eps:
        lm = modeles.get(e.get('linked_model_name'))
        op = e.get('operation')
        if lm is None and op in _CRUD:
            averti('crud_sans_modele', f'{_route(e)} est un « {op} » sans modèle lié : liez le modèle, ou passez '
                   "l'opération en `custom`.", _route(e))
        if lm is not None and op in ('create', 'update', 'partial_update', 'retrieve', 'list'):
            acces = _objet(lm.get('access'))
            champs = ({f.get('name') for f in _dicts(lm.get('fields'))} | {r.get('name') for r in _dicts(lm.get('relationships'))}
                      | _CLES_IMPLICITES | {acces.get('owner_field') or _PROPRIETAIRE_DEFAUT})
            hors = sorted({k for s in (e.get('request_schema'), e.get('response_schema')) if isinstance(s, dict)
                           for k in s if k not in champs})
            if hors:
                averti('schema_crud_hors_modele', f"{_route(e)} ({op} de « {lm.get('name')} ») porte {', '.join(hors)}, "
                       "absent(s) du modèle : ajoutez-les au modèle, ou faites de la route une opération `custom`.", _route(e))
        for ref in _ROUTE.finditer(e['description'] if isinstance(e.get('description'), str) else ''):
            raison = resout(ref.group(0))
            if raison:
                averti('reference_non_resolue', f'La description de {_route(e)} cite {ref.group(0)} : {raison}.', _route(e))

    for r in _dicts(etat.get('business_rules')):
        for ref in _ROUTE.finditer(r.get('description') if isinstance(r.get('description'), str) else ''):
            raison = resout(ref.group(0))
            if raison:
                averti('reference_non_resolue', f"La règle « {r.get('title')} » cite {ref.group(0)} : {raison}.", r.get('title'))

    # ── Pages ─────────────────────────────────────────────────────────────────
    par_route = defaultdict(list)
    for p in _dicts(etat.get('pages')):
        if isinstance(p.get('route'), str):
            par_route[p['route']].append(p.get('name'))
        for c in _dicts(p.get('components')):
            for k, v in _objet(c.get('config')).items():
                texte = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                for ref in _ROUTE.finditer(texte):
                    raison = resout(ref.group(0))
                    if raison:
                        averti('reference_non_resolue', f"La page « {p.get('name')} » ({c.get('type')}, réglage "
                               f'« {k} ») cite {ref.group(0)} : {raison}.', p.get('name'))
            lm = modeles.get(c.get('linked_model'))
            if lm is not None:
                acces = _objet(lm.get('access'))
                champs = ({f.get('name') for f in _dicts(lm.get('fields'))} | {r.get('name') for r in _dicts(lm.get('relationships'))}
                          | {'id', acces.get('owner_field') or _PROPRIETAIRE_DEFAUT})
                hors = [f for f in _liste(c.get('fields')) if f not in champs]
                if hors:
                    averti('page_champ_hors_modele', f"La page « {p.get('name')} » ({c.get('type')} « {c.get('label')} ») "
                           f"affiche {', '.join(map(str, hors))}, absent(s) du modèle « {lm.get('name')} » : un champ "
                           "calculé se déclare dans la réponse de la route qui l'alimente.", p.get('name'))
    for route, noms in par_route.items():
        if len(noms) > 1:
            averti('page_route_double', f"Les pages {', '.join(map(str, noms))} ont la même route « {route} ».", route)
    return resultat
