"""Moteur « modal » du chat (contrat modal-ia I5) : l'IA du lab, dans le compte Modal de l'utilisateur.

Choix documenté (contrat § 8) : **appel direct à I1.5**, pas `lab_ai.chat`. La boucle d'outils
(api/ia/boucle.py) a une horloge de tour de 90 s sous les 120 s de gunicorn : chaque appel doit
être borné par le temps RESTANT du tour, attente du démarrage à froid comprise. `lab_ai.chat`
attend jusqu'à `LAB_AI_WAIT_S` (90 s) puis laisse `LAB_AI_TIMEOUT_S` (120 s) à l'appel, sans
lien avec cette horloge ; il refuse aussi toute la réponse quand un seul `arguments` est
illisible, là où la boucle le rend au modèle en erreur pour qu'il se corrige. Ici on garde donc
l'adaptateur compatible OpenAI de la boucle (`fournisseurs.reponse_openai`) et on n'ajoute que
la remise de la clé et l'appel à Modal, avec les règles de `lab_ai.py` :

- clé demandée à oauth-hub **à chaque appel** du modèle (jamais mise en cache : une
  désactivation ou un budget atteint prennent effet au tour suivant, voire à l'appel suivant) ;
- **jeton de l'utilisateur** (azp `app-builder`), corps vide : c'est son compte qui paie (D1) ;
- `allow_redirects=False` partout (requests renverrait `Modal-Key`/`Modal-Secret` ou le jeton
  à l'hôte de la redirection) ; une 3xx est un échec comme un autre ;
- jamais `str(exc)` d'une exception `requests` (elle porte l'URL), `raise … from None` ;
  journal : type d'erreur et code HTTP seulement ; messages fixes ;
- 503 de Modal (aucun conteneur) ⇒ nouvel essai (1, 2, 4… plafonné à 10 s) jusqu'au délai,
  puis `warming`.

Les erreurs sont des `lab_ai.LabAIError(code, state)` (I3 v7 : phrase, lien et texte du lien
choisis par le client commun selon l'état que rend oauth-hub) : la vue les rend par
`exc.as_dict()`. `lab_ai.py` reste copié à l'identique (sha256) : on n'en utilise que la
classe publique `LabAIError` (et `status_view` pour `GET /api/ai-status/`).

Délais : l'interface joue ses tours en tâche de fond (api/ia/differe.py), sans horloge. Ce qui suit ne
vaut que pour un `POST /api/chat/` tenu dans la requête (sans `differe`) : son horloge est celle du tour
(`boucle.HORLOGE_S`, 90 s, sous les 120 s de gunicorn) ; `LAB_AI_WAIT_S` (90 ici) ne fait que
plafonner l'attente d'un démarrage à froid à l'intérieur de ce tour. `LAB_AI_TIMEOUT_S` n'est
lu que par `lab_ai.py`, qui ne sert ici qu'à `GET /api/ai-status/` (demande de clé, 15 s).
"""
from __future__ import annotations

import logging
import time

import requests as http_requests
from django.conf import settings

from .. import budget
from ..lab_ai import LabAIError
from . import differe, fournisseurs

log = logging.getLogger(__name__)

SERVICE = 'chat'                 # nom du service de backend/lab-ai.json
_HUB_TIMEOUT_S = 15              # oauth-hub : appel court, réseau interne
_RETRY_CAP_S = 10.0              # attente maximale entre deux essais d'un modèle qui démarre
# Tour en tâche de fond : ni l'un ni l'autre n'est un délai d'attente normal. Le premier borne un
# modèle qui ne démarre jamais (les gabarits laissent 10 min), le second une connexion morte.
DEMARRAGE_MAX_S = 900.0
LECTURE_DIFFEREE_S = 900.0
_MIN_ESSAI_S = 5.0               # en dessous, on ne relance pas un essai


def _reglage(nom, defaut):
    valeur = getattr(settings, nom, None)
    return defaut if valeur in (None, '') else valeur


def application() -> str:
    return str(_reglage('LAB_AI_APP', getattr(settings, 'KEYCLOAK_CLIENT_ID', '') or ''))


def adresse_hub() -> str:
    return str(_reglage('LAB_AI_OAUTH_HUB_URL', 'http://oauth-hub-backend:8000')).rstrip('/')


def _attente_max() -> float:
    try:
        return float(_reglage('LAB_AI_WAIT_S', 90))
    except (TypeError, ValueError):
        return 90.0


def _echec(code: str, ou: str, statut=None, etat=None):
    if statut is None:
        log.warning('IA modal : %s, échec %s.', ou, code)
    else:
        log.warning('IA modal : %s, HTTP %s, échec %s.', ou, statut, code)
    # Phrase, lien et texte du lien : ceux du client commun (I3 v7, `LabAIError(code, state)`),
    # jamais recalculés ici. `state` hors liste ⇒ None (fait par `LabAIError`).
    exc = LabAIError(code, etat)
    exc.__cause__ = None         # comme `from None` : jamais l'exception `requests` d'origine
    raise exc


def cle(jeton_utilisateur: str) -> tuple[str, dict]:
    """(URL de base du service `chat`, en-têtes Modal) pour cet utilisateur — I1.5, à chaque appel."""
    app = application()
    if not app or not isinstance(jeton_utilisateur, str) or not jeton_utilisateur:
        _echec('not_allowed', 'identité absente')
    url = f'{adresse_hub()}/api/ai/{app}/key'
    try:
        resp = http_requests.post(url, headers={'Authorization': f'Bearer {jeton_utilisateur}'},
                                  timeout=_HUB_TIMEOUT_S, allow_redirects=False)
    except http_requests.RequestException as exc:
        _echec('unavailable', f'oauth-hub injoignable ({type(exc).__name__})')
    if resp.status_code == 200:
        try:
            corps = resp.json()
            key_id, key_secret, endpoints = corps['key_id'], corps['key_secret'], corps['endpoints']
        except (ValueError, KeyError, TypeError, AttributeError):
            _echec('unavailable', 'clé illisible', 200)
        if not (isinstance(key_id, str) and key_id and isinstance(key_secret, str) and key_secret
                and isinstance(endpoints, dict)):
            _echec('unavailable', 'clé illisible', 200)
        base = endpoints.get(SERVICE)
        if not isinstance(base, str) or not base:
            # Service absent de l'activation (définition changée) : à mettre à jour (I3 v7).
            _echec('not_ready', f'service {SERVICE} absent', etat='outdated')
        return base.rstrip('/'), {'Modal-Key': key_id, 'Modal-Secret': key_secret,
                                  'Content-Type': 'application/json'}
    if resp.status_code == 409:
        try:
            corps = resp.json()
            code, etat = corps.get('code'), corps.get('state')
        except (ValueError, AttributeError):
            code = etat = None
        if code == 'not_ready':
            _echec('not_ready', 'clé', 409, etat=etat)
        if code == 'budget_reached':
            _echec('budget', 'clé', 409)
        _echec('unavailable', 'clé', 409)
    if resp.status_code == 403:
        _echec('not_allowed', 'clé', 403)
    _echec('unavailable', 'clé', resp.status_code)


def _depassement(resp) -> bool:
    """Un 400 de vLLM « contexte trop long » ? (texte lu pour décider, jamais rendu)."""
    try:
        return resp.status_code in (400, 413) and budget.est_un_depassement(resp.text or '')
    except Exception:  # noqa: BLE001
        return False


def appeler(jeton_utilisateur: str, fiche: dict, systeme_stable: str, systeme_variable: str, messages: list,
            outils: list | None, max_tokens: int, timeout: float, format_json=False,
            suivi=None, imposer=False) -> fournisseurs.Reponse:
    """Un appel `chat/completions` à l'environnement Modal de l'utilisateur, borné par `timeout`
    (le temps restant du tour) — ou, avec `suivi` (tour en tâche de fond, api/ia/differe.py), sans
    horloge de tour : on attend le démarrage tant que quelqu'un attend la réponse. Même charge utile que Mistral/Albert, SANS `model` (I3 v4)."""
    debut = time.monotonic()
    if suivi is None:
        fin = debut + max(min(float(timeout), _attente_max() + _MIN_ESSAI_S), _MIN_ESSAI_S)
    else:
        fin = debut + DEMARRAGE_MAX_S
    payload = {'max_tokens': max_tokens,
               'messages': [{'role': 'system', 'content': systeme_stable + '\n\n' + systeme_variable}] + messages}
    if outils:
        payload['tools'] = outils
        # Imposé (api/ia/direct.py) : la grammaire du serveur garantit un appel aux arguments conformes.
        payload['tool_choice'] = 'required' if imposer else 'auto'
    if format_json:
        payload['response_format'] = {'type': 'json_object'}

    base, entetes = cle(suivi.jeton if suivi is not None else jeton_utilisateur)
    url = base + '/v1/chat/completions'
    delai = 1.0
    while True:
        if suivi is not None and suivi.arrete():
            differe.abandon()
        restant = LECTURE_DIFFEREE_S if suivi is not None else fin - time.monotonic()
        try:
            resp = http_requests.post(url, headers=entetes, json=payload,
                                      timeout=(min(10, max(restant, 1)), max(restant, 1)),
                                      allow_redirects=False)
        except http_requests.Timeout:
            _echec('timeout', f'service {SERVICE}')
        except http_requests.RequestException as exc:
            _echec('unavailable', f'service {SERVICE} injoignable ({type(exc).__name__})')
        if resp.status_code == 503:
            if time.monotonic() + delai + _MIN_ESSAI_S > fin:
                _echec('warming', f'service {SERVICE}', 503)
            time.sleep(delai)
            delai = min(delai * 2, _RETRY_CAP_S)
            continue
        if resp.status_code != 200:
            if _depassement(resp):
                raise fournisseurs.ErreurFournisseur(413, '', depassement=True) from None
            if resp.status_code == 400 and payload.get('tool_choice') == 'required':
                log.warning('IA modal : appel d’outil imposé refusé par le serveur, reprise en automatique.')
                payload['tool_choice'] = 'auto'
                continue
            _echec('unavailable', f'service {SERVICE}', resp.status_code)
        try:
            donnees = resp.json()
            choix = donnees['choices'][0]
            message = choix.get('message') or {}
            if not isinstance(message, dict) or not isinstance(message.get('content') or '', (str, list)):
                raise TypeError
            if not isinstance(message.get('tool_calls') or [], list) or not all(
                    isinstance(a, dict) for a in message.get('tool_calls') or []):
                raise TypeError
            return fournisseurs.reponse_openai(donnees, choix, message)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            _echec('bad_response', f'service {SERVICE}')
