"""Chantier modal-ia, secteur D — moteur « modal » du chat (contrat I5, v4).

Aucun appel réseau : oauth-hub (I1.5) et l'endpoint Modal sont remplacés par un faux
`requests.post` qui aiguille d'après l'URL. Les jetons de l'utilisateur sont de vrais RS256
(socle.Base). Ce qui est vérifié :
- un tour d'outil complet par le moteur `modal` (mêmes outils, mêmes messages `tool`) ;
- la clé est redemandée à oauth-hub avec le jeton de l'utilisateur, à CHAQUE appel ;
- pas de `model` dans la requête (I3 v4), aucune redirection suivie ;
- `ai_not_ready` (409 + `manage_url`), `ai_budget`, `ai_not_allowed`, `ai_warming`,
  `ai_timeout`, `ai_unavailable`, `ai_bad_response` — jamais 500 ; corps = `LabAIError.as_dict()`
  (v7 : `manage_label` et `state` selon l'état que rend oauth-hub, lien du budget vers « Mes clés ») ;
- `GET /api/ai-status/` (vue commune `lab_ai.status_view`) avec un vrai jeton RS256 ;
- la borne de 6 appels ;
- aucun secret (clé Modal, jeton, URL) dans les réponses ni dans les journaux ;
- Claude, Mistral, Albert et le coffre ne changent pas.
"""
import json
import logging
import time
from types import SimpleNamespace
from unittest import mock

import requests
from django.test import override_settings

from api import budget
from api.ia import boucle, differe, direct, modal
from api.lab_ai import LabAIError
from api.models import PatchApplication

from .ia import doubler_i3
from .socle import Base, _spec_complete

__all__ = ['ModalChatTests', 'ModalErreursTests', 'ModalReglagesTests', 'ModalEtatTests', 'ModalRuntimeTests', 'ModalDiffereTests']

PRODUIT = {'nom': 'Produit', 'champs': [{'nom': 'poids', 'type': 'decimal'}]}
HUB = 'http://faux-hub:8000'
CLE_URL = f'{HUB}/api/ai/app-builder/key'
BASE_MODAL = 'https://alice--lab-app-builder-chat.modal.run'
CHAT_URL = BASE_MODAL + '/v1/chat/completions'
AI = '/oauth-hub/ai?app=app-builder'
KEY_ID = 'wk-IDENTIFIANT-SECRET'
KEY_SECRET = 'ws-SECRET-DE-PROXY-NE-PAS-VOIR'
CLE_OK = {'app': 'app-builder', 'auth_scheme': 'modal-proxy', 'key_id': KEY_ID, 'key_secret': KEY_SECRET,
          'endpoints': {'chat': BASE_MODAL}}


class Resp:
    def __init__(self, status, body=None, text=''):
        self.status_code = status
        self._body = body
        self.text = text or (json.dumps(body) if body is not None else '')

    def json(self):
        if self._body is None:
            raise ValueError('pas de JSON')
        return self._body


def rep(contenu='', appels=(), fin=None):
    message = {'role': 'assistant', 'content': contenu}
    if appels:
        message['tool_calls'] = [{'id': i, 'type': 'function', 'function': {'name': n, 'arguments': a}}
                                 for i, n, a in appels]
    return Resp(200, {'choices': [{'message': message, 'finish_reason': fin or ('tool_calls' if appels else 'stop')}],
                      'usage': {'prompt_tokens': 50, 'completion_tokens': 10}})


class FauxReseau:
    """Aiguille les `requests.post` : oauth-hub (clé) d'un côté, Modal de l'autre.
    Chaque réponse est un `Resp` ou une exception ; une liste vide ⇒ appel de trop."""

    def __init__(self, modal_reps=(), hub_reps=None):
        self.modal = list(modal_reps)
        self.hub = hub_reps            # None ⇒ CLE_OK à chaque demande
        self.appels = []

    def __call__(self, url, **kw):
        self.appels.append((url, json.loads(json.dumps(kw, default=str))))
        if url == CLE_URL:
            if self.hub is None:
                return Resp(200, CLE_OK)
            r = self.hub.pop(0)
        elif url == CHAT_URL:
            if not self.modal:
                raise AssertionError('appel Modal de trop')
            r = self.modal.pop(0)
        else:
            raise AssertionError(f'URL inattendue : {url}')
        if isinstance(r, Exception):
            raise r
        return r

    def vers(self, url):
        return [kw for u, kw in self.appels if u == url]


class Horloge:
    """Temps simulé pour le module modal : `sleep` avance l'horloge, sans attendre."""

    def __init__(self):
        self.t = 1000.0
        self.sommeils = []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.sommeils.append(s)
        self.t += s


@override_settings(LAB_AI_APP='app-builder', LAB_AI_OAUTH_HUB_URL=HUB, LAB_AI_WAIT_S=90)
class _ModalBase(Base):

    def setUp(self):
        super().setUp()
        self.doublees = doubler_i3(self)
        self.alice = self.client_de('alice')
        # Des clés au coffre ne changent rien au moteur `modal` (et inversement).
        self.coffre('alice', claude='cle-de-alice', mistral='cle-mistral-de-alice')
        resp = self.alice.post('/api/apps/', _spec_complete(), format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        self.app_id = resp.json()['id']
        self.corps = {'app_id': self.app_id, 'provider': 'modal', 'model': 'modal-code',
                      'messages': [{'role': 'user', 'content': 'Une boutique'}]}

    def chat(self, reseau, horloge=None, client=None, **corps):
        horloge = horloge or Horloge()
        with mock.patch.object(modal.http_requests, 'post', side_effect=reseau), \
                mock.patch.object(modal, 'time', SimpleNamespace(monotonic=horloge.monotonic, sleep=horloge.sleep)), \
                self.assertLogs(level='DEBUG') as journal:
            logging.getLogger('api').info('début du tour')     # assertLogs exige au moins une ligne
            resp = (client or self.alice).post('/api/chat/', {**self.corps, **corps}, format='json')
        self.journal = '\n'.join(journal.output)
        return resp

    def sans_secret(self, resp):
        tout = resp.content.decode() + '\n' + self.journal
        for secret in (KEY_ID, KEY_SECRET, BASE_MODAL, HUB, 'modal.run', 'faux-hub',
                       self.alice._credentials['HTTP_AUTHORIZATION'].split()[1]):
            self.assertNotIn(secret, tout)


# ═══ Tour d'outils ══════════════════════════════════════════════════════════════

class ModalChatTests(_ModalBase):

    def test_un_tour_d_outil_avec_un_faux_endpoint(self):
        reseau = FauxReseau([
            rep('', [('m1', 'ecrire_modeles', json.dumps({'modeles': [PRODUIT]}))]),
            rep('', [('m2', 'ecrire_api', json.dumps({'modeles': ['Produit'], 'operations': ['lister']}))]),
            rep('Le poids est ajouté.'),
        ])
        resp = self.chat(reseau)
        self.assertEqual(resp.status_code, 200, resp.content)
        d = resp.json()
        self.assertEqual((d['provider'], d['model']), ('modal', 'modal-code'))
        self.assertEqual(d['content'], 'Le poids est ajouté.')
        self.assertEqual(d['proposal']['operations'][0]['cible'], {'type': 'modele', 'nom': 'Produit'})
        self.assertEqual(d['usage']['calls'], 3)
        self.assertFalse(PatchApplication.objects.filter(app_id=self.app_id).exists())

        # Clé : redemandée à CHAQUE appel, avec le jeton de l'utilisateur, corps vide, sans redirection.
        cles = reseau.vers(CLE_URL)
        self.assertEqual(len(cles), 3)
        jeton = self.alice._credentials['HTTP_AUTHORIZATION']
        for kw in cles:
            self.assertEqual(kw['headers'], {'Authorization': jeton})
            self.assertNotIn('json', kw)
            self.assertNotIn('data', kw)
            self.assertIs(kw['allow_redirects'], False)

        # Modal : en-têtes du proxy, pas de `model`, outils du mode direct (api/ia/direct.py).
        appels = reseau.vers(CHAT_URL)
        self.assertEqual(len(appels), 3)
        for kw in appels:
            self.assertIs(kw['allow_redirects'], False)
            self.assertEqual((kw['headers']['Modal-Key'], kw['headers']['Modal-Secret']), (KEY_ID, KEY_SECRET))
            self.assertNotIn('Authorization', kw['headers'])
            self.assertNotIn('model', kw['json'])
            self.assertLessEqual(kw['json']['max_tokens'], 4_096)
        p1 = appels[0]['json']
        self.assertEqual(p1['tool_choice'], 'required')
        self.assertEqual({t['function']['name'] for t in p1['tools']}, direct.NOMS)
        self.assertEqual(p1['messages'][0]['role'], 'system')
        p2 = appels[1]['json']['messages']
        self.assertEqual(p2[-2]['role'], 'assistant')
        self.assertEqual(p2[-2]['tool_calls'][0]['id'], 'm1')
        self.assertEqual((p2[-1]['role'], p2[-1]['tool_call_id'], p2[-1]['name']), ('tool', 'm1', 'ecrire_modeles'))
        self.assertIn('Produit', p2[-1]['content'])
        self.sans_secret(resp)

    def test_arguments_illisibles_rendus_au_modele(self):
        reseau = FauxReseau([rep('', [('m1', 'lire_elements', '{pas du json')]), rep('Pardon.')])
        resp = self.chat(reseau)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['content'], 'Pardon.')
        dernier = reseau.vers(CHAT_URL)[1]['json']['messages'][-1]
        self.assertEqual((dernier['role'], dernier['tool_call_id']), ('tool', 'm1'))
        self.assertIn('illisibles', dernier['content'])

    def test_nombre_d_appels_borne_par_tour(self):
        reseau = FauxReseau([rep('', [(f'l{i}', 'ecrire_modeles', json.dumps({'modeles': [PRODUIT]}))])
                             for i in range(12)])
        resp = self.chat(reseau)
        self.assertEqual(resp.status_code, 200, resp.content)
        d = resp.json()
        self.assertEqual(len(reseau.vers(CHAT_URL)), boucle.MAX_APPELS_DIRECT)
        self.assertEqual(len(reseau.vers(CLE_URL)), boucle.MAX_APPELS_DIRECT)
        self.assertEqual(d['usage']['calls'], boucle.MAX_APPELS_DIRECT)
        self.assertIn("limite d'étapes", d['content'])

    def test_modele_qui_demarre_503_puis_reponse(self):
        horloge = Horloge()
        reseau = FauxReseau([Resp(503), Resp(503), rep('Prêt.')])
        resp = self.chat(reseau, horloge)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['content'], 'Prêt.')
        self.assertEqual(horloge.sommeils, [1.0, 2.0])
        self.assertEqual(len(reseau.vers(CLE_URL)), 1)     # une clé par appel du modèle, pas par essai

    def test_panne_apres_un_premier_appel_termine_le_tour(self):
        reseau = FauxReseau([rep('', [('o1', 'ecrire_modeles', json.dumps({'modeles': [PRODUIT]}))]),
                             Resp(500, text=f'erreur interne {KEY_SECRET}')])
        resp = self.chat(reseau)
        self.assertEqual(resp.status_code, 200, resp.content)
        d = resp.json()
        self.assertEqual(len(d['proposal']['operations']), 1)
        self.assertIn("Le service d'IA est indisponible", d['content'])
        self.sans_secret(resp)

    def test_contexte_trop_long_refuse_par_le_modele(self):
        reseau = FauxReseau([Resp(400, text="This model's maximum context length is 32768 tokens")])
        resp = self.chat(reseau)
        self.assertEqual(resp.status_code, 413, resp.content)
        self.assertEqual(resp.json()['code'], 'context_too_large')


# ═══ Erreurs : forme uniforme, jamais 500 ══════════════════════════════════════

class ModalErreursTests(_ModalBase):

    def attendre(self, resp, statut, code, lien, etiquette=None, etat=None):
        """`lien` : None (pas de lien) ou l'URL attendue ; `True` = « Mes IA » de cette app."""
        self.assertEqual(resp.status_code, statut, resp.content)
        d = resp.json()
        self.assertEqual(d['code'], code)
        self.assertTrue(d['detail'])
        if lien:
            self.assertEqual(d['manage_url'], AI if lien is True else lien)
            self.assertEqual(d['manage_label'], etiquette or "Activer l'IA de cette application")
        else:
            self.assertNotIn('manage_url', d)
            self.assertNotIn('manage_label', d)
        if etat is None:
            self.assertNotIn('state', d)
        else:
            self.assertEqual(d['state'], etat)
        # Le corps est exactement celui du client commun (I3 v7), sans rien de plus.
        exc = LabAIError(code[3:], etat)
        self.assertEqual(d, exc.as_dict())
        self.sans_secret(resp)
        return d

    def test_ia_non_activee_ai_not_ready_avec_lien(self):
        reseau = FauxReseau(hub_reps=[Resp(409, {'code': 'not_ready', 'state': None, 'manage_url': '/oauth-hub/ai',
                                                 'detail': "L'IA de cette application n'est pas activée pour ce compte."})])
        resp = self.chat(reseau)
        self.attendre(resp, 409, 'ai_not_ready', True)
        self.assertEqual(reseau.vers(CHAT_URL), [])       # rien n'est parti vers Modal
        self.assertNotEqual(resp.json()['code'], 'key_not_configured')

    def test_ia_en_construction_dit_l_etat_et_le_bon_lien(self):
        """v7 : 409 `not_ready` + `state: building` ⇒ « en cours de construction », lien « Suivre… »."""
        reseau = FauxReseau(hub_reps=[Resp(409, {'code': 'not_ready', 'state': 'building',
                                                 'manage_url': '/oauth-hub/ai'})])
        d = self.attendre(self.chat(reseau), 409, 'ai_not_ready', True, 'Suivre la construction', 'building')
        self.assertIn('en cours de construction', d['detail'])
        self.assertEqual(reseau.vers(CHAT_URL), [])

    def test_ia_en_echec_ou_a_l_arret(self):
        for etat, etiquette in (('error', "Voir l'erreur et relancer"), ('stopping', 'Voir « Mes IA »'),
                                ('outdated', "Mettre à jour l'IA")):
            with self.subTest(etat=etat):
                reseau = FauxReseau(hub_reps=[Resp(409, {'code': 'not_ready', 'state': etat})])
                self.attendre(self.chat(reseau), 409, 'ai_not_ready', True, etiquette, etat)

    def test_etat_hors_liste_ignore(self):
        for etat in ('ready', 'inconnu', 42, None):
            with self.subTest(etat=etat):
                reseau = FauxReseau(hub_reps=[Resp(409, {'code': 'not_ready', 'state': etat})])
                self.attendre(self.chat(reseau), 409, 'ai_not_ready', True)

    def test_service_chat_absent_de_l_activation(self):
        reseau = FauxReseau(hub_reps=[Resp(200, {**CLE_OK, 'endpoints': {'image': BASE_MODAL}})])
        self.attendre(self.chat(reseau), 409, 'ai_not_ready', True, "Mettre à jour l'IA", 'outdated')

    def test_budget_atteint(self):
        """v7 : le remède d'un budget épuisé n'est pas « Activer » : lien vers « Mes clés »."""
        reseau = FauxReseau(hub_reps=[Resp(409, {'code': 'budget_reached', 'cost_month_usd': 28.4, 'cap_usd': 28})])
        d = self.attendre(self.chat(reseau), 409, 'ai_budget', '/oauth-hub/keys', 'Voir ma consommation Modal')
        self.assertIn('mois prochain', d['detail'])

    def test_refus_d_oauth_hub(self):
        self.attendre(self.chat(FauxReseau(hub_reps=[Resp(403, {'code': 'forbidden'})])), 403, 'ai_not_allowed', None)

    def test_oauth_hub_en_panne_ou_injoignable(self):
        for r in (Resp(500), Resp(409, {'code': 'busy'}), Resp(200, {'key_id': KEY_ID}),
                  requests.ConnectionError(f'Max retries exceeded with url: {CLE_URL}')):
            with self.subTest(r=type(r).__name__):
                self.attendre(self.chat(FauxReseau(hub_reps=[r])), 502, 'ai_unavailable', None)

    def test_aucune_redirection_suivie(self):
        reseau = FauxReseau(hub_reps=[Resp(302, None)])
        self.attendre(self.chat(reseau), 502, 'ai_unavailable', None)
        self.assertEqual(len(reseau.appels), 1)
        reseau = FauxReseau([Resp(307, None)])
        self.attendre(self.chat(reseau), 502, 'ai_unavailable', None)
        self.assertEqual(len(reseau.vers(CHAT_URL)), 1)

    def test_modele_qui_ne_demarre_pas(self):
        horloge = Horloge()
        reseau = FauxReseau([Resp(503)] * 40)
        resp = self.chat(reseau, horloge)
        self.attendre(resp, 503, 'ai_warming', None)
        self.assertLessEqual(max(horloge.sommeils), 10.0)
        self.assertLessEqual(sum(horloge.sommeils), boucle.HORLOGE_S)

    def test_delai_depasse(self):
        reseau = FauxReseau([requests.Timeout(f'Read timed out: {CHAT_URL}')])
        self.attendre(self.chat(reseau), 504, 'ai_timeout', None)

    def test_modal_injoignable_ou_refuse(self):
        for r in (requests.ConnectionError(f'Max retries: {CHAT_URL}'), Resp(401), Resp(403), Resp(500)):
            with self.subTest(r=r):
                self.attendre(self.chat(FauxReseau([r])), 502, 'ai_unavailable', None)

    def test_reponse_illisible(self):
        for r in (Resp(200, None, text='<html>'), Resp(200, {'choices': []}), Resp(200, ['x']),
                  Resp(200, {'choices': [{'message': {'content': 12}}]}),
                  Resp(200, {'choices': [{'message': {'content': '', 'tool_calls': ['x']}}]})):
            with self.subTest(r=r.text):
                self.attendre(self.chat(FauxReseau([r])), 502, 'ai_bad_response', None)

    def test_aucun_secret_dans_la_trace(self):
        """Une erreur levée pendant une exception `requests` ne la garde pas en cause visible."""
        import traceback
        with mock.patch.object(modal.http_requests, 'post',
                               side_effect=requests.ConnectionError(f'url: {CLE_URL} {KEY_SECRET}')):
            try:
                modal.cle('un-jeton')
            except modal.LabAIError as exc:
                trace = ''.join(traceback.format_exception(exc))
            else:
                self.fail('LabAIError attendue')
        self.assertNotIn(KEY_SECRET, trace)
        self.assertNotIn('faux-hub', trace)


# ═══ Réglages : le moteur est proposé, sans clé ; le coffre ne change pas ═══════

class ModalReglagesTests(_ModalBase):

    def test_reglages_proposent_modal_sans_champ_de_cle(self):
        d = self.alice.get('/api/ai-settings/').json()
        par_id = {p['id']: p for p in d['providers']}
        self.assertEqual(list(par_id), ['claude', 'mistral', 'albert', 'modal'])
        m = par_id['modal']
        self.assertTrue(m['configured'])
        self.assertFalse(m['key_required'])
        self.assertEqual(m['manage_url'], AI)
        self.assertNotIn('manage_label', m)       # l'interface ne montre plus ce lien : le bandeau d'état le fait
        self.assertEqual(m['default_model'], 'modal-code')
        self.assertEqual([x['id'] for x in m['models']], ['modal-code'])
        for p in ('claude', 'mistral', 'albert'):
            self.assertNotIn('key_required', par_id[p])
        # Choisir le moteur `modal` est permis, comme les autres.
        r = self.alice.put('/api/ai-settings/', {'provider': 'modal'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()['preferences']['provider'], 'modal')

    def test_coffre_inchange(self):
        self.assertEqual(set(self.alice.get('/api/ai-keys/').json()),
                         {'claude_key_configured', 'mistral_key_configured', 'albert_key_configured'})
        r = self.alice.put('/api/ai-keys/', {'modal_key': 'x'}, format='json')
        self.assertEqual(r.status_code, 400)
        r = self.alice.put('/api/ai-keys/', {'None': 'x'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_choix_par_defaut_inchange_sans_cle(self):
        bob = self.client_de('bob')
        self.assertEqual(bob.get('/api/ai-settings/').json()['preferences']['provider'], 'claude')
        self.assertEqual(self.alice.get('/api/ai-settings/').json()['preferences']['provider'], 'claude')

    def test_catalogue_et_estimation(self):
        cat = self.alice.get('/api/models/').json()
        self.assertEqual(cat['providers']['modal']['default'], 'modal-code')
        est = self.alice.post('/api/chat/estimate/', self.corps, format='json').json()['context']
        self.assertEqual((est['provider'], est['model'], est['context_window']), ('modal', 'modal-code', 32_768))
        self.assertTrue(est['fits'])
        self.assertEqual(budget.sortie(budget.modele('modal')), 4_096)

    def test_lab_ai_json_declare_un_service_chat(self):
        from pathlib import Path
        d = json.loads((Path(__file__).resolve().parent.parent.parent / 'lab-ai.json').read_text())
        self.assertEqual(d['provider'], 'modal')
        self.assertEqual([(s['name'], s['kind']) for s in d['services']], [('chat', 'chat')])


# ═══ État de l'IA : GET /api/ai-status/ (vue commune, contrat modal-ia I3 v7) ════

class ModalEtatTests(_ModalBase):

    def etat(self, reponse, client=None):
        with mock.patch('api.lab_ai.requests.post', side_effect=[reponse]) as post:
            resp = (client or self.alice).get('/api/ai-status/')
        return resp, post

    def test_prete(self):
        resp, post = self.etat(Resp(200, CLE_OK))
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {'ready': True, 'code': None, 'state': None})
        self.assertEqual(resp['Cache-Control'], 'no-store')
        # La clé est demandée avec le jeton de l'utilisateur, à l'adresse d'App Builder ; jamais rendue.
        self.assertEqual(post.call_args.args[0], CLE_URL)
        self.assertEqual(post.call_args.kwargs['headers']['Authorization'],
                         self.alice._credentials['HTTP_AUTHORIZATION'])
        for secret in (KEY_ID, KEY_SECRET, BASE_MODAL):
            self.assertNotIn(secret, resp.content.decode())

    def test_en_construction(self):
        resp, _ = self.etat(Resp(409, {'code': 'not_ready', 'state': 'building'}))
        self.assertEqual(resp.status_code, 200, resp.content)
        d = resp.json()
        self.assertEqual((d['ready'], d['code'], d['state']), (False, 'not_ready', 'building'))
        self.assertEqual((d['manage_url'], d['manage_label']), (AI, 'Suivre la construction'))

    def test_budget(self):
        resp, _ = self.etat(Resp(409, {'code': 'budget_reached'}))
        d = resp.json()
        self.assertEqual((d['ready'], d['code']), (False, 'budget'))
        self.assertEqual((d['manage_url'], d['manage_label']), ('/oauth-hub/keys', 'Voir ma consommation Modal'))

    def test_oauth_hub_injoignable(self):
        resp, _ = self.etat(requests.ConnectionError(f'url: {CLE_URL}'))
        self.assertEqual(resp.status_code, 502, resp.content)
        self.assertEqual(resp.json()['code'], 'ai_unavailable')
        self.assertNotIn('faux-hub', resp.content.decode())

    def test_sans_jeton_refuse(self):
        from rest_framework.test import APIClient
        with mock.patch('api.lab_ai.requests.post') as post:
            resp = APIClient().get('/api/ai-status/')
        self.assertIn(resp.status_code, (401, 403))
        post.assert_not_called()

    def test_definition_d_app_builder(self):
        """`backend/lab-ai.json` est exigé ici (App Builder a l'IA) et porte son titre (I1.4 v7)."""
        from pathlib import Path
        from api import lab_ai
        path = Path(lab_ai.__file__).resolve().parent.parent / 'lab-ai.json'
        self.assertTrue(path.is_file(), 'backend/lab-ai.json absent')
        data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(data['title'], 'App Builder')
        self.assertEqual(data['services'], [{'name': 'chat', 'kind': 'chat', 'model': 'qwen3-4b-instruct'}])


# ═══ État du modèle chez Modal : GET /api/ai-runtime/ ════════════════════════════

class ModalRuntimeTests(_ModalBase):
    RELEVE = {'state': 'starting', 'phase': 'load', 'since': '2026-12-30T16:48:10+00:00', 'error': None}

    def etat(self, reponse):
        with mock.patch('api.ia.etat.http_requests.get', side_effect=[reponse]) as get:
            resp = self.alice.get('/api/ai-runtime/')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp['Cache-Control'], 'no-store')
        return resp.json(), get

    def test_releve_du_service_chat(self):
        d, get = self.etat(Resp(200, {'app': 'app-builder', 'services': {'chat': self.RELEVE}, 'error_code': None,
                                      'checked_at': '2026-12-30T16:50:00+00:00', 'refreshing': True}))
        self.assertEqual({k: d[k] for k in self.RELEVE}, self.RELEVE)
        self.assertEqual((d['refreshing'], d['error_code'], d['checked_at']), (True, None, '2026-12-30T16:50:00+00:00'))
        self.assertIn('T', d['now'])
        self.assertEqual(get.call_args.args[0], f'{HUB}/api/ai/app-builder/runtime')
        self.assertEqual(get.call_args.kwargs['headers']['Authorization'], self.alice._credentials['HTTP_AUTHORIZATION'])
        self.assertIs(get.call_args.kwargs['allow_redirects'], False)

    def test_pas_encore_de_releve_ou_releve_en_echec(self):
        d, _ = self.etat(Resp(200, {'services': None, 'error_code': None, 'refreshing': True}))
        self.assertEqual((d['state'], d['refreshing']), (None, True))
        d, _ = self.etat(Resp(200, {'services': None, 'error_code': 'credential_refused', 'refreshing': False}))
        self.assertEqual((d['state'], d['error_code']), (None, 'credential_refused'))

    def test_echecs_jamais_500_ni_adresse(self):
        for reponse, code in ((Resp(409, {'code': 'not_ready', 'state': None}), 'not_ready'),
                              (Resp(404, {'code': 'not_found'}), 'unavailable'),      # oauth-hub plus ancien
                              (Resp(302, {}), 'unavailable'), (Resp(200, None, 'html'), 'unavailable'),
                              (Resp(200, ['x']), 'unavailable'),
                              (requests.ConnectionError(f'url: {HUB}'), 'unavailable')):
            with self.subTest(code=code, reponse=reponse):
                d, _ = self.etat(reponse)
                self.assertEqual((d['state'], d['error_code']), (None, code))
                self.assertNotIn('faux-hub', json.dumps(d))

    def test_sans_jeton_refuse(self):
        from rest_framework.test import APIClient
        with mock.patch('api.ia.etat.http_requests.get') as get:
            self.assertIn(APIClient().get('/api/ai-runtime/').status_code, (401, 403))
        get.assert_not_called()


# ═══ Tour en tâche de fond : plus de limite de 90 s ══════════════════════════════

class ModalDiffereTests(_ModalBase):

    def setUp(self):
        super().setUp()
        self.addCleanup(differe._tours.clear)

    def lancer(self, reseau, horloge=None):
        """POST différé ; le fil garde les doublures jusqu'à la fin du test."""
        horloge = horloge or Horloge()
        for p in (mock.patch.object(modal.http_requests, 'post', side_effect=reseau),
                  mock.patch.object(modal, 'time', SimpleNamespace(monotonic=horloge.monotonic, sleep=horloge.sleep))):
            p.start()
            self.addCleanup(p.stop)
        resp = self.alice.post('/api/chat/', {**self.corps, 'differe': True}, format='json')
        self.assertEqual(resp.status_code, 202, resp.content)
        return f"/api/chat/tours/{resp.json()['tour']}/"

    def attendre(self, url, client=None):
        fin = time.monotonic() + 10
        while time.monotonic() < fin:
            r = (client or self.alice).get(url)
            self.assertEqual(r.status_code, 200, r.content)
            if r.json()['etat'] == 'fini':
                return r.json()
            time.sleep(0.02)
        self.fail('tour jamais fini')

    def test_demarrage_de_quatre_minutes_puis_reponse(self):
        horloge = Horloge()
        reseau = FauxReseau([Resp(503)] * 30 + [rep('Bonjour')])
        d = self.attendre(self.lancer(reseau, horloge))
        self.assertGreater(sum(horloge.sommeils), 240)            # bien au-delà des 90 s d'avant
        self.assertEqual((d['statut'], d['reponse']['content']), (200, 'Bonjour'))
        # Le temps laissé au modèle pour répondre n'est plus ce qui reste d'un tour.
        self.assertTrue(all(kw['timeout'][1] == modal.LECTURE_DIFFEREE_S for kw in reseau.vers(CHAT_URL)))

    def test_plusieurs_appels_lents(self):
        horloge = Horloge()

        def lent(url, **kw):
            horloge.t += 80 if url == CHAT_URL else 0
            return base(url, **kw)
        base = FauxReseau([rep('', [('c1', 'verifier_spec', '{}')]), rep('', [('c2', 'verifier_spec', '{}')]), rep('Fini')])
        with mock.patch.object(boucle, 'time', SimpleNamespace(monotonic=horloge.monotonic)):
            d = self.attendre(self.lancer(lent, horloge))
        self.assertEqual(d['reponse']['content'], 'Fini')
        self.assertEqual(d['reponse']['usage']['calls'], 3)

    def test_erreur_rendue_avec_son_statut(self):
        d = self.attendre(self.lancer(FauxReseau(hub_reps=[Resp(409, {'code': 'budget_reached'})])))
        self.assertEqual((d['statut'], d['reponse']['code']), (409, 'ai_budget'))

    def test_modele_qui_ne_demarre_jamais_est_borne(self):
        horloge = Horloge()
        d = self.attendre(self.lancer(FauxReseau([Resp(503)] * 500), horloge))
        self.assertEqual(d['reponse']['code'], 'ai_warming')
        self.assertLessEqual(sum(horloge.sommeils), modal.DEMARRAGE_MAX_S)

    def _bloque(self):
        """Un modèle qui démarre sans fin : le fil tourne en 503 jusqu'à son arrêt."""
        reseau = FauxReseau()
        reseau.modal = mock.MagicMock()
        reseau.modal.pop.side_effect = lambda i: (time.sleep(0.01), Resp(503))[1]
        horloge = Horloge()
        horloge.sleep = lambda s: None
        return reseau, horloge

    def test_abandon_arrete_les_appels(self):
        reseau, horloge = self._bloque()
        url = self.lancer(reseau, horloge)
        suivi = differe._tours[url.split('/')[-2]]
        self.assertEqual(self.alice.get(url).json(), {'etat': 'en_cours'})
        self.assertEqual(self.alice.delete(url).status_code, 204)
        fin = time.monotonic() + 5
        while suivi.fini_a is None and time.monotonic() < fin:
            time.sleep(0.02)
        self.assertIsNotNone(suivi.fini_a)
        self.assertEqual(self.alice.get(url).json()['code'], 'tour_perdu')

    def test_plus_personne_n_attend(self):
        suivi = differe.Suivi('a', 'j')
        self.assertFalse(suivi.arrete())
        suivi.vu -= differe.ABANDON_S + 1
        self.assertTrue(suivi.arrete())

    def test_jeton_rafraichi_par_la_lecture(self):
        reseau, horloge = self._bloque()
        url = self.lancer(reseau, horloge)
        suivi = differe._tours[url.split('/')[-2]]
        neuf = self.client_de('alice', exp=int(time.time()) + 999)
        neuf.get(url)
        self.assertEqual(f'Bearer {suivi.jeton}', neuf._credentials['HTTP_AUTHORIZATION'])
        self.alice.delete(url)

    def test_tour_d_autrui_introuvable(self):
        reseau, horloge = self._bloque()
        url = self.lancer(reseau, horloge)
        bob = self.client_de('bob')
        self.assertEqual(bob.get(url).status_code, 404)
        bob.delete(url)
        self.assertEqual(self.alice.get(url).json(), {'etat': 'en_cours'})
        self.alice.delete(url)
        self.assertEqual(self.alice.get('/api/chat/tours/inconnu/').status_code, 404)

    def test_trop_de_tours(self):
        with mock.patch.object(differe, 'MAX_EN_COURS', 0):
            resp = self.alice.post('/api/chat/', {**self.corps, 'differe': True}, format='json')
        self.assertEqual((resp.status_code, resp.json()['code']), (502, 'ai_unavailable'))
