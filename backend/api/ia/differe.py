"""Tours de chat en tâche de fond, pour l'IA du lab (moteur `modal`).

Un modèle éteint met 3 à 4 minutes à démarrer et une longue réponse peut en prendre plusieurs : tenu
dans une requête HTTP, un tour devait finir en 90 s et échouait (« n'a pas répondu à temps »). Ici le
tour vit dans un fil du serveur ; l'écran le suit par des lectures courtes.

- `POST /api/chat/ {…, "differe": true}` ⇒ 202 `{"tour": "<id>"}` ;
- `GET /api/chat/tours/<id>/` ⇒ `{"etat": "en_cours"}` ou `{"etat": "fini", "statut", "reponse"}` (ce
  qu'aurait rendu `POST /api/chat/` : statut HTTP et corps) ; 404 si inconnu (serveur relancé) ;
- `DELETE` ⇒ 204, abandon.

En mémoire du processus : gunicorn n'a qu'un worker (gunicorn.conf.py ; ne pas monter
WEB_CONCURRENCY ici). Chaque lecture apporte un jeton frais (celui de l'envoi expire en quelques
minutes) et prouve que quelqu'un attend : sans lecture pendant `ABANDON_S`, le tour s'arrête, pour ne
pas payer un GPU pour personne. Un appel au modèle déjà parti n'est pas interrompu, son résultat est ignoré.
"""
import logging
import secrets
import threading
import time

from django.db import connections

from ..lab_ai import LabAIError

log = logging.getLogger(__name__)

ABANDON_S = 120.0        # un onglet en arrière-plan ralentit ses minuteries à une par minute
GARDE_S = 600.0          # une réponse finie reste lisible : la lecture peut se perdre en route
MAX_EN_COURS = 12

_verrou = threading.Lock()
_tours: dict[str, 'Suivi'] = {}


class Suivi:
    def __init__(self, proprietaire: str, jeton: str):
        self.id = secrets.token_hex(16)
        self.proprietaire, self.jeton = proprietaire, jeton
        self.vu = time.monotonic()
        self.annule = False
        self.fini_a = None
        self.resultat = None          # (statut, corps)

    def arrete(self) -> bool:
        return self.annule or time.monotonic() - self.vu > ABANDON_S


def _menage():
    limite = time.monotonic() - GARDE_S
    for cle in [c for c, t in _tours.items() if t.fini_a is not None and t.fini_a < limite]:
        del _tours[cle]


def lancer(proprietaire: str, jeton: str, jouer) -> Suivi | None:
    """Joue `jouer(suivi) -> (statut, corps)` dans un fil ; None si trop de tours tournent déjà."""
    suivi = Suivi(proprietaire, jeton)
    with _verrou:
        _menage()
        if sum(t.fini_a is None for t in _tours.values()) >= MAX_EN_COURS:
            return None
        _tours[suivi.id] = suivi

    def fil():
        try:
            resultat = jouer(suivi)
        except Exception as exc:  # noqa: BLE001 — jamais le message : il peut porter une adresse
            log.error('Chat différé : erreur interne (%s).', type(exc).__name__)
            resultat = (500, {'error': "Erreur interne d'App Builder pendant la réponse."})
        finally:
            connections.close_all()
        suivi.resultat, suivi.fini_a = resultat, time.monotonic()

    threading.Thread(target=fil, name=f'chat-{suivi.id[:6]}', daemon=True).start()
    return suivi


def lire(cle: str, proprietaire: str, jeton) -> Suivi | None:
    with _verrou:
        _menage()
        suivi = _tours.get(cle)
    if suivi is None or suivi.proprietaire != proprietaire or suivi.annule:
        return None
    suivi.vu = time.monotonic()
    if isinstance(jeton, str) and jeton:
        suivi.jeton = jeton
    return suivi


def annuler(cle: str, proprietaire: str) -> None:
    suivi = lire(cle, proprietaire, None)
    if suivi is not None:
        suivi.annule = True


def abandon():
    """Lève l'arrêt d'un tour que plus personne n'attend (la réponse n'est lue par personne)."""
    raise LabAIError('unavailable')
