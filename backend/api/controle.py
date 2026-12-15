"""Contrôle strict du `data` d'une opération (App Builder v3, étape 2).

Une opération (`essayer_operations`, chat comme MCP) est refusée dès qu'une valeur
n'est pas permise, au lieu d'être corrigée en silence : un type de champ inconnu
devenait du texte, un `on_delete` mal écrit une suppression en cascade, une clé mal
nommée (`maxLength`) était ignorée. Chaque refus dit ce qui était attendu et, quand
c'est possible, ce que l'auteur voulait probablement écrire.

La tolérance de `patching.normaliser` (synonymes, clés alternatives) ne sert plus
qu'aux anciens patchs (`POST /api/apps/<id>/patch/`, import).

Conventions :
- une clé à `null` vaut « non fournie » (profil strict des modèles légers, où
  toute propriété est présente) ;
- le premier refus d'une valeur arrête l'examen de cette valeur, pas celui des
  autres clés : une opération rend toutes ses fautes d'un coup.
"""
import difflib
import re

from . import conformite

# ── Listes fermées propres aux opérations (les autres sont dans conformite) ───
METHODES = ('GET', 'POST', 'PUT', 'PATCH', 'DELETE')
OPERATIONS_D_ENDPOINT = ('list', 'create', 'retrieve', 'update', 'partial_update', 'delete', 'custom')
TYPES_DE_RELATION = ('FK', 'M2M', 'O2O')
ON_DELETE = ('CASCADE', 'SET_NULL', 'PROTECT', 'DO_NOTHING')
TYPES_D_INTERACTION = ('display', 'navigation', 'click', 'submit', 'form', 'drag', 'keyboard', 'timer',
                       'upload', 'realtime_event', 'other')
ETAPES_D_ENDPOINT = ('auth_check', 'validate', 'db_query', 'db_write', 'serialize', 'transform', 'error',
                     'custom', 'enqueue_job', 'external_call', 'notify')
ETAPES_DE_PIPELINE = ('trigger', 'service_call', 'transform', 'state_update', 'navigate', 'error', 'poll_job',
                      'enqueue_job', 'client_compute')
TYPES_DE_COMPOSANT = ('table', 'form', 'chart', 'card', 'custom', 'map', 'viewer_3d', 'game_canvas',
                      'timeseries_chart', 'calendar', 'video_player', 'pdf_viewer', 'markdown', 'qr_code', 'graph',
                      'wizard', 'chat', 'job_progress', 'share_manager', 'secret_form', 'file_browser', 'kanban')
GENRES_DE_REGLE = ('invariant', 'validation', 'side_effect', 'access')
AUTH_D_API_EXTERNE = ('none', 'app_key', 'user_key', 'oauth_hub')
APPELS_D_API_EXTERNE = ('backend', 'job')
TYPES_DE_CONTRAINTE = ('unique', 'check')
PORTEES_DE_SECRET = ('user', 'app')

# Clés d'opération et de cible.
CLES_D_OPERATION = ('op', 'cible', 'data', 'nouveau_nom')
CLES_DE_CIBLE = ('type', 'nom', 'modele', 'groupe', 'page')

# Noms que les IA emploient à la place du bon : proposés en priorité.
_ALIAS_DE_CLE = {
    'maxlength': 'max_length', 'max_len': 'max_length', 'length': 'max_length',
    'target': 'to_model', 'model': 'to_model', 'related_model': 'to_model', 'to': 'to_model',
    'linked_model': 'linked_model_name', 'on_delete_action': 'on_delete', 'reltype': 'rel_type',
    'relation_type': 'rel_type', 'kind_of_relation': 'rel_type',
    'services': 'service_names', 'groups': 'endpoint_group_names', 'endpoint_groups': 'endpoint_group_names',
    'rule': 'description', 'text': 'description', 'desc': 'description', 'help': 'help_text',
    'choices': 'values', 'enum': 'values', 'options': 'values', 'nullable': 'required',
    'is_required': 'required', 'is_unique': 'unique', 'minimum': 'min', 'maximum': 'max',
    'defaut': 'default', 'default_value': 'default', 'roles': 'required_roles', 'params': 'query_params',
    'request': 'request_schema', 'response': 'response_schema', 'body': 'request_schema',
    'name': 'nom', 'target_type': 'type', 'new_name': 'nouveau_nom', 'rename_to': 'nouveau_nom',
    'operation': 'op', 'action': 'op', 'target_name': 'nom', 'model_name': 'modele', 'group': 'groupe',
    'page_name': 'page',
}
# Synonymes de valeurs (ceux que `patching.normaliser` acceptait) : la proposition.
_ALIAS_DE_VALEUR = {
    'integer': 'int', 'number': 'decimal', 'float': 'decimal', 'double': 'decimal', 'money': 'decimal',
    'currency': 'decimal', 'monnaie': 'decimal', 'montant': 'decimal', 'boolean': 'bool', 'str': 'string',
    'char': 'string', 'varchar': 'string', 'slug': 'string', 'uuid': 'string', 'time': 'string',
    'timestamp': 'datetime', 'timestamp_tz': 'datetime', 'longtext': 'text', 'long_text': 'text',
    'object': 'json', 'dict': 'json', 'array': 'json', 'list': 'json', 'jsonb': 'json',
    'choice': 'enum', 'select': 'enum', 'password': 'secret', 'token': 'secret', 'api_key': 'secret',
    'file': 'storage_file', 'image': 'storage_file', 'upload': 'storage_file', 'photo': 'storage_file',
    'document': 'storage_file', 'point': 'geo_point', 'latlng': 'geo_point', 'polygon': 'geometry',
    'uri': 'url', 'link': 'url', 'mail': 'email',
    'foreignkey': 'FK', 'fk': 'FK', 'manytoone': 'FK', 'many_to_one': 'FK', 'manytomany': 'M2M', 'm2m': 'M2M',
    'many_to_many': 'M2M', 'onetoone': 'O2O', 'o2o': 'O2O', 'one_to_one': 'O2O',
    'index': 'list', 'getall': 'list', 'get_all': 'list', 'post': 'create', 'add': 'create', 'get': 'retrieve',
    'detail': 'retrieve', 'read': 'retrieve', 'put': 'update', 'replace': 'update', 'patch': 'partial_update',
    'destroy': 'delete', 'remove': 'delete',
    'set_null': 'SET_NULL', 'setnull': 'SET_NULL', 'null': 'SET_NULL', 'cascade': 'CASCADE',
    'protect': 'PROTECT', 'restrict': 'PROTECT', 'do_nothing': 'DO_NOTHING', 'nothing': 'DO_NOTHING',
    # Étapes d'endpoint et de pipeline.
    'db_read': 'db_query', 'db_select': 'db_query', 'query': 'db_query', 'select': 'db_query', 'fetch': 'db_query',
    'db_insert': 'db_write', 'db_update': 'db_write', 'db_save': 'db_write', 'insert': 'db_write', 'save': 'db_write',
    'auth': 'auth_check', 'authenticate': 'auth_check', 'permission': 'auth_check', 'check': 'validate',
    'validation': 'validate', 'serialise': 'serialize', 'respond': 'serialize', 'response': 'serialize',
    'api_call': 'external_call', 'http_call': 'external_call', 'call_service': 'service_call', 'call': 'service_call',
    'redirect': 'navigate', 'enqueue': 'enqueue_job', 'queue': 'enqueue_job',
}

class _Controle:
    """Accumule les refus d'une opération : {chemin, recu, attendu, suggestion, message}."""

    def __init__(self):
        self.refus = []

    def refuser(self, chemin, recu, attendu, message, suggestion=None):
        r = {'chemin': chemin, 'recu': recu, 'attendu': attendu, 'message': message}
        if suggestion is not None:
            r['suggestion'] = suggestion
        self.refus.append(r)


def _proche(valeur, permis, alias=None):
    """La valeur permise que l'auteur voulait probablement écrire, ou None."""
    if not isinstance(valeur, str) or not valeur:
        return None
    brut = valeur.strip()
    for candidat in (brut, brut.lower(), brut.upper(),
                     re.sub(r'(?<!^)(?=[A-Z])', '_', brut).lower(),
                     brut.lower().replace('-', '_').replace(' ', '_')):
        if candidat in permis and candidat != valeur:
            return candidat
    for dico in (alias or {}, _ALIAS_DE_VALEUR):
        cle = brut.lower().replace('-', '_').replace(' ', '_')
        if dico.get(cle) in permis:
            return dico[cle]
        if dico.get(cle.replace('_', '')) in permis:
            return dico[cle.replace('_', '')]
    proches = difflib.get_close_matches(brut, list(permis), n=1, cutoff=0.6)
    if not proches:
        proches = difflib.get_close_matches(brut.lower(), [p.lower() for p in permis], n=1, cutoff=0.6)
        proches = [p for p in permis if p.lower() in proches]
    return proches[0] if proches else None


def _cle_proche(cle, permises):
    if not isinstance(cle, str):
        return None
    snake = re.sub(r'(?<!^)(?=[A-Z])', '_', cle).lower().replace('-', '_')
    for candidat in (snake, _ALIAS_DE_CLE.get(cle.lower()), _ALIAS_DE_CLE.get(snake),
                     _ALIAS_DE_CLE.get(snake.replace('_', ''))):
        if candidat in permises:
            return candidat
    proches = difflib.get_close_matches(snake, list(permises), n=1, cutoff=0.7)
    return proches[0] if proches else None


def _court(valeur):
    """Valeur reçue, raccourcie pour un message."""
    texte = repr(valeur) if not isinstance(valeur, str) else valeur
    return texte if len(texte) <= 60 else texte[:57] + '…'


def _liste_permise(permis):
    return ', '.join(permis)


# ── Vérificateurs : (controle, chemin, valeur) -> None ────────────────────────

def texte(c, chemin, v):
    if not isinstance(v, str):
        c.refuser(chemin, v, 'texte', f'{chemin} attend un texte (reçu : {_court(v)})')


def booleen(c, chemin, v):
    if not isinstance(v, bool):
        suggestion = {'true': True, 'false': False, '1': True, '0': False}.get(str(v).strip().lower())
        c.refuser(chemin, v, 'true ou false', f'{chemin} attend true ou false (reçu : {_court(v)})',
                  suggestion)


def entier(minimum=None):
    def verifier(c, chemin, v):
        if isinstance(v, bool) or not isinstance(v, int) or (minimum is not None and v < minimum):
            borne = f' ≥ {minimum}' if minimum is not None else ''
            suggestion = int(v) if isinstance(v, str) and v.strip().isdigit() else None
            c.refuser(chemin, v, f'entier{borne}', f'{chemin} attend un entier{borne} (reçu : {_court(v)})',
                      suggestion)
    return verifier


def nombre(c, chemin, v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        suggestion = None
        if isinstance(v, str):
            try:
                suggestion = float(v) if '.' in v else int(v)
            except ValueError:
                pass
        c.refuser(chemin, v, 'nombre', f'{chemin} attend un nombre (reçu : {_court(v)})', suggestion)


def parmi(permis, alias=None):
    def verifier(c, chemin, v):
        if v not in permis:
            suggestion = _proche(v, permis, alias)
            message = f'{chemin} « {_court(v)} » n\'est pas permis ; permis : {_liste_permise(permis)}'
            if suggestion:
                message += f' ; proposition : {suggestion}'
            c.refuser(chemin, v, list(permis), message, suggestion)
    return verifier


def noms(c, chemin, v):
    """Liste de noms (textes non vides)."""
    if isinstance(v, str):
        c.refuser(chemin, v, 'liste de textes', f'{chemin} attend une liste de textes, pas un texte seul',
                  [v])
        return
    if not isinstance(v, list) or not all(isinstance(n, str) and n.strip() for n in v):
        c.refuser(chemin, v, 'liste de textes', f'{chemin} attend une liste de textes non vides (reçu : {_court(v)})')


def objet_ou_liste(c, chemin, v):
    if not isinstance(v, (dict, list)):
        c.refuser(chemin, v, 'objet ou liste', f'{chemin} attend un objet ou une liste (reçu : {_court(v)})')


def objet_libre(c, chemin, v):
    if not isinstance(v, dict):
        c.refuser(chemin, v, 'objet', f'{chemin} attend un objet (reçu : {_court(v)})')


def valeur_json(c, chemin, v):
    """Défaut d'un champ : texte, nombre, booléen, liste ou objet (stocké en JSON)."""
    if not isinstance(v, (str, int, float, bool, list, dict)):
        c.refuser(chemin, v, 'valeur JSON', f'{chemin} attend une valeur JSON (reçu : {_court(v)})')


def texte_ou_noms(c, chemin, v):
    if isinstance(v, str):
        return
    noms(c, chemin, v)


def objet(schema, obligatoires=()):
    def verifier(c, chemin, v):
        examiner(c, chemin, v, schema, obligatoires)
    return verifier


def liste_de(schema, obligatoires=(), cle_nom=None):
    def verifier(c, chemin, v):
        if not isinstance(v, list):
            c.refuser(chemin, v, 'liste', f'{chemin} attend une liste (reçu : {_court(v)})')
            return
        for i, x in enumerate(v):
            nom = x.get(cle_nom) if cle_nom and isinstance(x, dict) else None
            sous = f'{chemin}[{nom}]' if isinstance(nom, str) and nom.strip() else f'{chemin}[{i}]'
            examiner(c, sous, x, schema, obligatoires)
    return verifier


def examiner(c, chemin, valeur, schema, obligatoires=()):
    """Contrôle un objet selon `schema` ({clé: vérificateur}) : clés inconnues refusées."""
    if not isinstance(valeur, dict):
        c.refuser(chemin, valeur, 'objet', f'{chemin} attend un objet (reçu : {_court(valeur)})')
        return
    for cle in obligatoires:
        if valeur.get(cle) in (None, ''):
            c.refuser(f'{chemin}.{cle}', None, 'obligatoire', f'{chemin}.{cle} est obligatoire')
    for cle, v in valeur.items():
        if v is None:
            continue
        if cle not in schema:
            suggestion = _cle_proche(cle, schema)
            message = f'{chemin} : clé « {cle} » inconnue ; clés permises : {_liste_permise(schema)}'
            if suggestion:
                message += f' ; proposition : {suggestion}'
            c.refuser(f'{chemin}.{cle}', cle, list(schema), message, suggestion)
            continue
        schema[cle](c, f'{chemin}.{cle}', v)


# ── Schémas par genre de cible (la table des opérations du prompt) ────────────

CHAMP = {
    'type': parmi(conformite.TYPES_DE_CHAMP), 'required': booleen, 'unique': booleen, 'unique_ci': booleen,
    'max_length': entier(1), 'default': valeur_json, 'help_text': texte, 'values': noms,
    'min': nombre, 'max': nombre, 'max_bytes': entier(1), 'srid': entier(0), 'pattern': texte,
    'geometry_kind': texte, 'accept': noms, 'secret_scope': parmi(PORTEES_DE_SECRET),
}
RELATION = {
    'rel_type': parmi(TYPES_DE_RELATION), 'to_model': texte, 'related_name': texte, 'on_delete': parmi(ON_DELETE),
}
ACCES = {
    'scope': parmi(conformite.PORTEES), 'owner_field': texte, 'parent': texte, 'share_model': texte,
    'public_flag': texte, 'reason': texte,
    'rules': liste_de({'action': parmi(conformite.ACTIONS_D_ACCES), 'who': noms}, ('action',)),
    'hidden_fields': liste_de({'field': texte, 'unless': texte}, ('field',)),
}
ETATS = {
    'field': texte, 'initial': texte, 'values': noms, 'frozen_in': noms,
    'transitions': liste_de({'from': texte_ou_noms, 'to': texte, 'by': noms, 'action': texte,
                             'side_effects': noms}, ('to',)),
}
CONTRAINTE = {'kind': parmi(TYPES_DE_CONTRAINTE), 'fields': noms, 'condition': texte, 'name': texte}
ETAPE_D_ENDPOINT = {'label': texte, 'type': parmi(ETAPES_D_ENDPOINT), 'description': texte}
ETAPE_DE_PIPELINE = {'label': texte, 'type': parmi(ETAPES_DE_PIPELINE), 'description': texte,
                     'service_name': texte, 'service_method': texte, 'data_flow': texte, 'on_error': texte}
PARAMETRE = {'name': texte, 'type': texte, 'required': booleen, 'description': texte}
AUTH = {'mode': parmi(conformite.MODES_AUTH), 'caller': texte, 'key_source': texte, 'reason': texte}
COMPOSANT = {'type': parmi(TYPES_DE_COMPOSANT), 'label': texte, 'linked_model': texte, 'fields': noms,
             'config': objet_libre}

SCHEMAS = {
    'meta': {'name': texte, 'project_name': texte, 'description': texte,
             'app_type': parmi(conformite.TYPES_CONSTRUCTIBLES), 'uses_email': booleen},
    'groupe_requis': {},
    'regle': {'description': texte, 'applies_to': texte, 'kind': parmi(GENRES_DE_REGLE), 'enforced_by': noms},
    'role': {'kind': parmi(conformite.GENRES_DE_ROLE), 'description': texte, 'implies': noms, 'on_model': texte},
    'job': {'kind': parmi(conformite.GENRES_DE_JOB), 'trigger': texte, 'input_model': texte, 'tracked_by': texte,
            'concurrency': texte, 'heavy': booleen, 'description': texte},
    'integration': {'mode': texte, 'description': texte},
    'api_externe': {'purpose': texte, 'auth': parmi(AUTH_D_API_EXTERNE), 'called_from': parmi(APPELS_D_API_EXTERNE),
                    'description': texte},
    'modele': {'description': texte, 'order': entier(0), 'kind': parmi(conformite.GENRES_DE_MODELE),
               'access': objet(ACCES), 'states': objet(ETATS),
               'constraints': liste_de(CONTRAINTE, ('kind',), 'name'),
               # Créer un modèle et ses champs d'un coup reste permis.
               'fields': liste_de({**CHAMP, 'name': texte}, ('name',), 'name'),
               'relationships': liste_de({**RELATION, 'name': texte}, ('name',), 'name')},
    'champ': CHAMP,
    'relation': RELATION,
    'groupe_endpoints': {'description': texte, 'order': entier(0)},
    'endpoint': {'description': texte, 'order': entier(0), 'operation': parmi(OPERATIONS_D_ENDPOINT),
                 'linked_model_name': texte, 'auth_required': booleen, 'public_reason': texte,
                 'required_roles': noms, 'request_schema': objet_ou_liste, 'response_schema': objet_ou_liste,
                 'query_params': liste_de(PARAMETRE, ('name',), 'name'),
                 'steps': liste_de(ETAPE_D_ENDPOINT, ('type',)), 'auth': objet(AUTH)},
    'service': {'endpoint_group_names': noms},
    'page': {'route': texte, 'layout': parmi(conformite.LAYOUTS), 'order': entier(0), 'service_names': noms,
             'components': liste_de(COMPOSANT, ('type',)), 'public': booleen, 'public_reason': texte,
             'required_roles': noms},
    'interaction': {'type': parmi(TYPES_D_INTERACTION), 'description': texte, 'order': entier(0)},
    'pipeline': {'description': texte, 'trigger_interaction': texte, 'order': entier(0),
                 'steps': liste_de(ETAPE_DE_PIPELINE, ('type',))},
}

# Ce qu'il faut faire au lieu d'écrire ces clés dans `data`.
_AILLEURS = {
    ('groupe_endpoints', 'endpoints'): 'une opération par route : {"op": "upsert", "cible": {"type": "endpoint", '
                                       '"groupe": "<groupe>", "nom": "METHODE /chemin/"}}',
    ('page', 'interactions'): 'une opération par interaction : cible {"type": "interaction", "page": "<page>"}',
    ('page', 'pipelines'): 'une opération par pipeline : cible {"type": "pipeline", "page": "<page>"}',
    ('modele', 'remove_fields'): 'pour retirer un champ : {"op": "remove", "cible": {"type": "champ", ...}}',
    ('modele', 'remove_relationships'): 'pour retirer une relation : {"op": "remove", "cible": {"type": "relation", ...}}',
}
# Clé qui répète le nom de la cible : tolérée si elle lui est égale (ce n'est pas une correction).
_CLE_DU_NOM = {'regle': 'title', 'integration': 'type'}


def controler_data(type_cible: str, data, nom: str = '') -> list[dict]:
    """Refus du `data` d'un upsert sur une cible de genre `type_cible` (liste vide : rien à redire)."""
    c = _Controle()
    if data is None:
        return []
    if not isinstance(data, dict):
        c.refuser('data', data, 'objet', f'data attend un objet (reçu : {_court(data)})')
        return c.refus
    if type_cible == 'extension':
        return []  # un élément d'extension est libre (contrat v2, I1)
    schema = SCHEMAS.get(type_cible)
    if schema is None:
        return []
    if type_cible == 'groupe_requis' and any(v is not None for v in data.values()):
        c.refuser('data', data, 'rien', 'un groupe requis n\'a pas de data : seul son nom compte')
        return c.refus
    for (genre, cle), conseil in _AILLEURS.items():
        if genre == type_cible and data.get(cle) is not None:
            c.refuser(f'data.{cle}', cle, list(schema), f'data.{cle} n\'est pas permis ici : {conseil}')
    reste = {k: v for k, v in data.items() if (type_cible, k) not in _AILLEURS}
    if type_cible != 'meta':
        cle_nom = _CLE_DU_NOM.get(type_cible, 'name')
        if reste.get(cle_nom) is not None:
            if reste[cle_nom] != nom:
                c.refuser(f'data.{cle_nom}', reste[cle_nom], nom,
                          f'data.{cle_nom} « {_court(reste[cle_nom])} » diffère du nom de la cible « {nom} » : '
                          'le nom est dans la cible ; pour renommer, op « rename » avec « nouveau_nom »')
            reste = {k: v for k, v in reste.items() if k != cle_nom}
    examiner(c, 'data', reste, schema)
    return c.refus


def controler_forme(op) -> list[dict]:
    """Clés inconnues dans l'opération ou dans sa cible (« target » pour « cible »…)."""
    c = _Controle()
    if not isinstance(op, dict):
        return []
    for cle in op:
        if cle not in CLES_D_OPERATION:
            suggestion = {'target': 'cible', 'payload': 'data', 'values': 'data', 'fields': 'data'}.get(cle) \
                or _cle_proche(cle, CLES_D_OPERATION)
            message = f'clé « {cle} » inconnue dans l\'opération ; clés permises : {_liste_permise(CLES_D_OPERATION)}'
            if suggestion:
                message += f' ; proposition : {suggestion}'
            c.refuser(cle, cle, list(CLES_D_OPERATION), message, suggestion)
    cible = op.get('cible')
    if isinstance(cible, dict):
        for cle in cible:
            if cle not in CLES_DE_CIBLE:
                suggestion = _cle_proche(cle, CLES_DE_CIBLE)
                message = f'cible : clé « {cle} » inconnue ; clés permises : {_liste_permise(CLES_DE_CIBLE)}'
                if suggestion:
                    message += f' ; proposition : {suggestion}'
                c.refuser(f'cible.{cle}', cle, list(CLES_DE_CIBLE), message, suggestion)
    if op.get('op') in ('remove', 'rename') and op.get('data') not in (None, {}):
        c.refuser('data', op.get('data'), 'rien', f'« data » n\'a de sens qu\'avec upsert (reçu avec {op.get("op")})')
    if op.get('op') in ('upsert', 'remove') and op.get('nouveau_nom') not in (None, ''):
        c.refuser('nouveau_nom', op.get('nouveau_nom'), 'rien', '« nouveau_nom » ne sert qu\'avec op « rename »')
    return c.refus


def sans_nuls(data):
    """`data` sans ses clés à null (« non fournie »), récursivement dans les objets."""
    if isinstance(data, dict):
        return {k: sans_nuls(v) for k, v in data.items() if v is not None}
    if isinstance(data, list):
        return [sans_nuls(x) for x in data]
    return data
