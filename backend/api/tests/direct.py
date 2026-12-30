"""Mode direct (api/ia/direct.py) : la conduite du petit modèle de l'IA du lab.

Rejoue ce qui a échoué le 2026-12-30 : opérations décrites en prose, accent dans le nom de projet,
groupe avec `data`, demande d'accord sans fin, relation vers un modèle pas encore créé."""
import json

from api import budget, patching
from api.ia import boucle, direct
from api.models import PatchApplication

from .modal import FauxReseau, Resp, _ModalBase, CHAT_URL, rep

__all__ = ['DirectTests', 'DirectTourTests']


def appel(nom, i='c1', **entree):
    return (i, nom, json.dumps(entree, ensure_ascii=False))


def dire(message, **k):
    return appel('repondre', 'r', message=message, **k)


TRAJET = {'nom': 'Trajet', 'champs': [
    {'nom': 'distance', 'type': 'decimal', 'obligatoire': True}, {'nom': 'dénivelé', 'type': 'entier'},
    {'nom': 'difficulté', 'type': 'choix', 'valeurs': ['facile', 'moyen', 'difficile']}, {'nom': 'tracé', 'type': 'trace'},
    {'nom': 'created_at', 'type': 'date_heure'}],
    'relations': [{'nom': 'gare_depart', 'vers': 'Gare'}]}


class DirectTests(_ModalBase):
    """La traduction, sans modèle."""

    def setUp(self):
        super().setUp()
        self.spec = {'name': 'Mon Application', 'project_name': '', 'app_type': 'django-angular'}

    def etat(self, *messages, spec=None):
        return direct.EtatDirect(spec or self.spec, [{'role': 'user', 'content': m} for m in messages])

    def ok(self, etat, outil, **entree):
        texte, erreur = etat.executer(outil, entree)
        self.assertFalse(erreur, texte)
        return json.loads(texte)

    def test_nommer_l_application_et_le_groupe_de_l_utilisateur(self):
        e = self.etat('Le groupe a utiliser ets amis')
        r = self.ok(e, 'definir_application', titre='Randonnée', nom_de_projet='Randonnée', groupes=['Amis', 'randonneurs'])
        self.assertEqual((e.etat['name'], e.etat['project_name'], e.etat['required_groups']), ('Randonnée', 'randonnee', ['amis']))
        self.assertIn('randonneurs', r['remarques'][0])

    def test_modeles_accents_types_et_relation_en_attente(self):
        e = self.etat('trajets')
        r = self.ok(e, 'ecrire_modeles', modeles=[TRAJET])
        self.assertIn('Gare', r['remarques'][0])
        self.ok(e, 'ecrire_modeles', modeles=[{'nom': 'gares', 'champs': [{'nom': 'position', 'type': 'point'}]},
                                              {'nom': 'Utilisateur', 'champs': []}])
        modeles = {m['name']: m for m in e.etat['data_models']}
        self.assertEqual(set(modeles), {'Trajet', 'Gares'})
        self.assertEqual({f['name']: f['type'] for f in modeles['Trajet']['fields']},
                         {'distance': 'decimal', 'denivele': 'int', 'difficulte': 'enum', 'trace': 'geometry'})
        self.assertEqual(modeles['Trajet']['relationships'][0]['to_model'], 'Gares')
        self.assertEqual(modeles['Trajet']['access']['scope'], 'owner')
        self.assertIn('postgis', [i['type'] for i in e.etat['integrations']])
        # Rien ne se recrée ni ne se perd en complétant.
        self.ok(e, 'ecrire_modeles', modeles=[{'nom': 'trajet', 'champs': [{'nom': 'duree', 'type': 'float'}]}])
        trajet = next(m for m in e.etat['data_models'] if m['name'] == 'Trajet')
        self.assertEqual(len(trajet['fields']), 5)

    def test_api_pages_regles_connexions(self):
        e = self.etat('x')
        self.ok(e, 'ecrire_modeles', modeles=[{'nom': 'Logement', 'champs': [{'nom': 'prix', 'type': 'decimal'}]}])
        self.ok(e, 'ecrire_api', modeles=['logements'])
        self.ok(e, 'ecrire_action_api', modele='Logement', methode='POST', chemin='logements/importer', description='Import')
        self.ok(e, 'ecrire_pages', pages=[{'nom': 'Logements', 'route': 'logements', 'contenus': [
            {'genre': 'tableau', 'modele': 'Logement', 'champs': ['prix']}, {'genre': 'carte', 'modele': 'Inconnu'}]}])
        self.ok(e, 'ecrire_pages', pages=[{'nom': 'logement', 'route': '', 'contenus': [{'genre': 'formulaire', 'modele': 'Logement'}]}])
        self.ok(e, 'ecrire_regles', regles=[{'titre': 'Prix positif', 'description': '…', 'modele': 'Logement'}])
        self.ok(e, 'ecrire_connexions', services_externes=[{'nom': 'Visorando', 'usage': 'tracés'}],
                taches=[{'nom': 'Relevé', 'description': 'prix', 'toutes_les_heures': 6}])
        groupe = e.etat['endpoint_groups'][0]
        self.assertEqual(len(groupe['endpoints']), 6)
        page = patching._vers_noms(e.etat)['pages'][0]
        self.assertEqual((page['route'], page['service_names'], len(page['components'])),
                         ('/logements', ['LogementService'], 3))
        self.assertEqual(e.etat['jobs'][0]['trigger'], 'every:6h')

    def test_renommer_et_supprimer(self):
        e = self.etat('x')
        self.ok(e, 'ecrire_modeles', modeles=[{'nom': 'Logement', 'champs': [{'nom': 'prix', 'type': 'decimal'}]}])
        self.ok(e, 'ecrire_api', modeles=['Logement'], operations=['lister'])
        self.ok(e, 'renommer', genre='champ', nom='Prix', dans='logement', nouveau_nom='prix nuit')
        self.assertEqual(e.etat['data_models'][0]['fields'][0]['name'], 'prix_nuit')
        self.ok(e, 'supprimer', elements=[{'genre': 'route_api', 'nom': 'get /api/logements'}])
        self.assertEqual(e.etat['endpoint_groups'][0]['endpoints'], [])
        _t, erreur = e.executer('supprimer', {'elements': [{'genre': 'champ', 'nom': 'x', 'dans': 'Rien'}]})
        self.assertTrue(erreur)

    def test_arguments_absurdes_jamais_d_exception(self):
        for nom in direct.NOMS:
            for entree in ({}, {'modeles': 'x', 'pages': [1], 'elements': [{}], 'regles': [{'titre': 3}], 'message': 4},
                           {'modeles': [{'nom': None, 'champs': [{'nom': 1}], 'relations': [None, {}]}],
                            'pages': [{'nom': 'P', 'contenus': [{'genre': []}]}] if nom == 'x' else [{}]}):
                e = self.etat('x')
                texte, _erreur = e.executer(nom, entree)
                json.loads(texte)

    def test_bloc_fixe_court_et_historique_allege(self):
        self.assertLess(direct.cout(), 3_300)
        longue = 'Voici :\n```json\n' + 'x' * 5000 + '\n```\n' + 'mot ' * 400
        fil = [{'role': 'user', 'content': 'besoin'}] + [{'role': 'assistant', 'content': longue}, {'role': 'user', 'content': 'oui'}] * 10
        court = direct.alleger(fil)
        self.assertEqual((court[0]['content'], court[-1]['content'], len(court)), ('besoin', 'oui', 1 + direct.HISTORIQUE_MESSAGES))
        self.assertTrue(all(len(m['content']) <= direct.HISTORIQUE_CARACTERES + 1 for m in court))

    def test_seul_le_moteur_du_lab_est_en_mode_direct(self):
        for fiche in budget.MODELES:
            self.assertEqual(bool(fiche.get('direct')), fiche['provider'] == 'modal', fiche['id'])


class DirectTourTests(_ModalBase):
    """Le tour entier, faux Modal."""

    def test_appel_impose_ecriture_puis_reponse(self):
        reseau = FauxReseau([rep(appels=[appel('ecrire_modeles', modeles=[TRAJET, {'nom': 'Gare', 'champs': []}])]),
                             rep(appels=[dire('Trajet et Gare sont créés. Quel groupe a accès ?')])])
        resp = self.chat(reseau, messages=[{'role': 'user', 'content': 'crée le modèle trajet'}])
        self.assertEqual(resp.status_code, 200, resp.content)
        d = resp.json()
        self.assertEqual(d['content'], 'Trajet et Gare sont créés. Quel groupe a accès ?')
        self.assertTrue(d['proposal']['auto'])
        self.assertEqual(d['proposal']['erreurs'], [])
        envoye = reseau.vers(CHAT_URL)[0]['json']
        self.assertEqual(envoye['tool_choice'], 'required')
        self.assertEqual({o['function']['name'] for o in envoye['tools']}, direct.NOMS)
        # Ce que rend le tour s'applique tel quel.
        r = self.alice.post(f'/api/apps/{self.app_id}/operations/',
                            {'operations': d['proposal']['operations'], 'base_version': d['proposal']['base_version']}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(PatchApplication.objects.count(), 1)

    def test_prose_sans_ecriture_est_renvoyee_une_fois(self):
        reseau = FauxReseau([rep('### ✅ Opération appliquée : `upsert`. Est-ce correct ?'),
                             rep(appels=[appel('ecrire_modeles', modeles=[TRAJET]), dire('Trajet est créé.')])])
        d = self.chat(reseau, messages=[{'role': 'user', 'content': 'Non tu utilises tes outils !!!'}]).json()
        self.assertEqual(d['content'], 'Trajet est créé.')
        self.assertTrue(d['proposal']['auto'])
        self.assertIn("Rien n'a été écrit", json.dumps(reseau.vers(CHAT_URL)[1]['json'], ensure_ascii=False))

    def test_pretention_maintenue_est_dementie(self):
        reseau = FauxReseau([rep(appels=[dire('J’ai créé le modèle.')])] * 2)
        d = self.chat(reseau, messages=[{'role': 'user', 'content': 'crée le modèle'}]).json()
        self.assertIn("Aucune modification n'a été faite", d['content'])
        self.assertIsNone(d['proposal'])

    def test_une_question_recoit_sa_reponse_en_un_appel(self):
        reseau = FauxReseau([rep(appels=[dire('Il y en a deux.')])])
        d = self.chat(reseau, messages=[{'role': 'user', 'content': 'Combien de modèles ?'}]).json()
        self.assertEqual((d['content'], d['usage']['calls']), ('Il y en a deux.', 1))

    def test_erreur_dans_le_meme_message_empeche_de_conclure(self):
        reseau = FauxReseau([rep(appels=[appel('ecrire_api', modeles=['Fantome']), dire('Fait.')]),
                             rep(appels=[appel('ecrire_modeles', modeles=[{'nom': 'Fantome', 'champs': []}])]),
                             rep(appels=[dire('Fantome est créé.')])])
        d = self.chat(reseau, messages=[{'role': 'user', 'content': 'ajoute Fantome'}]).json()
        self.assertEqual((d['content'], d['usage']['calls']), ('Fantome est créé.', 3))
        self.assertTrue(d['proposal']['auto'])

    def test_suppression_reste_a_valider(self):
        nom = self.alice.get(f'/api/apps/{self.app_id}/').json()['data_models'][0]['name']
        reseau = FauxReseau([rep(appels=[appel('supprimer', elements=[{'genre': 'modele', 'nom': nom}]), dire('À valider.')])])
        d = self.chat(reseau, messages=[{'role': 'user', 'content': f'supprime {nom}'}]).json()
        if d['proposal']['operations']:
            self.assertFalse(d['proposal']['auto'])

    def test_appel_impose_refuse_par_le_serveur(self):
        reseau = FauxReseau([Resp(400, {'error': 'tool_choice'}), rep(appels=[dire('Bonjour.')])])
        d = self.chat(reseau, messages=[{'role': 'user', 'content': 'Qui es-tu ?'}]).json()
        self.assertEqual(d['content'], 'Bonjour.')
        self.assertEqual([k['json']['tool_choice'] for k in reseau.vers(CHAT_URL)], ['required', 'auto'])

    def test_bornes(self):
        boucle_ = FauxReseau([rep(appels=[appel('ecrire_api', modeles=['Rien'])])] * boucle.MAX_ECHECS)
        d = self.chat(boucle_, messages=[{'role': 'user', 'content': 'ajoute une api'}]).json()
        self.assertEqual(d['usage']['calls'], boucle.MAX_ECHECS)
        self.assertIn('refusées', d['content'])
