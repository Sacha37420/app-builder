"""`GET /api/ai-runtime/` — où en est le modèle du chat chez Modal, pour l'utilisateur connecté.

Relais de `GET /api/ai/<app>/runtime` d'oauth-hub (relevé en lecture seule : ne réveille pas le GPU),
réduit au service `chat`. Toujours 200 pour un utilisateur connecté : un état qu'on ne sait pas lire
n'est pas une erreur du chat.

    {"state", "phase", "since", "error", "error_code", "checked_at", "refreshing"}

`state` : `stopped`, `pending`, `starting`, `ready`, `running`, `crashed`, `unknown`, ou null (pas encore
de relevé, ou relevé impossible : `error_code` dit pourquoi). `since` : début du conteneur ; l'écran
en tire la durée, d'où `now`, l'heure du serveur (celle du poste peut être décalée).
"""
import logging

import requests as http_requests
from django.utils import timezone
from rest_framework.decorators import api_view
from rest_framework.response import Response

from . import modal

log = logging.getLogger(__name__)
_CLES = ('state', 'phase', 'since', 'error')


def _corps(error_code=None, service=None, checked_at=None, refreshing=False) -> dict:
    service = service if isinstance(service, dict) else {}
    return {**{c: service.get(c) if isinstance(service.get(c), str) else None for c in _CLES},
            'error_code': error_code if isinstance(error_code, str) else None,
            'checked_at': checked_at if isinstance(checked_at, str) else None,
            'refreshing': refreshing is True, 'now': timezone.now().isoformat()}


def lire(jeton_utilisateur) -> dict:
    app = modal.application()
    if not app or not isinstance(jeton_utilisateur, str) or not jeton_utilisateur:
        return _corps('not_allowed')
    try:
        resp = http_requests.get(f'{modal.adresse_hub()}/api/ai/{app}/runtime',
                                 headers={'Authorization': f'Bearer {jeton_utilisateur}'},
                                 timeout=modal._HUB_TIMEOUT_S, allow_redirects=False)
        corps = resp.json()
    except (http_requests.RequestException, ValueError) as exc:
        log.warning('IA modal : état du modèle illisible (%s).', type(exc).__name__)
        return _corps('unavailable')
    if not isinstance(corps, dict):
        return _corps('unavailable')
    if resp.status_code != 200:
        return _corps(corps.get('code') if resp.status_code == 409 else 'unavailable')
    services = corps.get('services')
    return _corps(corps.get('error_code'), services.get(modal.SERVICE) if isinstance(services, dict) else None,
                  corps.get('checked_at'), corps.get('refreshing'))


@api_view(['GET'])
def runtime_view(request):
    reponse = Response(lire(request.auth))
    reponse['Cache-Control'] = 'no-store'
    return reponse
