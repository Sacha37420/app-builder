"""App Builder v3, étape 1 — cohérence croisée d'une spécification (`api/coherence.py`).

Chaque contrôle est essayé sur un écart provoqué, et la spec de référence, cohérente,
n'en donne aucun : un contrôle qui ne signale jamais rien ne se distingue pas d'un
contrôle absent.
"""
from copy import deepcopy

from django.test import SimpleTestCase

from api import coherence, conformite

__all__ = ['CoherenceCroiseeTests']


def _ep(method, path, op, modele=None, **extra):
    return {'method': method, 'path': path, 'operation': op, 'linked_model_name': modele,
            'response_schema': {'id': 'int'} if method != 'DELETE' else None, **extra}


def _coherente() -> dict:
    """Une petite bibliothèque où tout se tient."""
    return {
        'name': 'Bibliothèque', 'app_type': 'django-angular', 'project_name': 'biblio', 'required_groups': ['lecteurs'],
        'data_models': [
            {'name': 'Livre', 'kind': 'entity',
             'fields': [{'name': 'titre', 'type': 'string'}, {'name': 'disponible', 'type': 'bool', 'default': True}],
             'relationships': [],
             'access': {'scope': 'global', 'rules': [{'action': 'read', 'who': ['member']},
                                                    {'action': 'create', 'who': ['group:admins']}]},
             'constraints': [{'name': 'titre_unique', 'kind': 'unique', 'fields': ['titre']}]},
            {'name': 'Pret', 'kind': 'entity',
             'fields': [{'name': 'statut', 'type': 'enum', 'values': ['ouvert', 'rendu'], 'default': 'ouvert'},
                        {'name': 'note', 'type': 'string'}],
             'relationships': [{'name': 'livre', 'type': 'ForeignKey', 'to_model': 'Livre'}],
             'access': {'scope': 'owner', 'owner_field': 'owner_email', 'rules': [{'action': 'read', 'who': ['owner']},
                                                                                  {'action': 'create', 'who': ['member']}]},
             'states': {'field': 'statut', 'values': ['ouvert', 'rendu'], 'initial': 'ouvert',
                        'transitions': [{'from': ['ouvert'], 'to': 'rendu', 'action': 'POST /api/prets/{id}/rendre/',
                                         'by': ['owner']}]},
             'constraints': [{'name': 'un_pret_ouvert', 'kind': 'unique', 'fields': ['owner_email', 'livre'],
                              'condition': "statut = 'ouvert'"}]},
        ],
        'endpoint_groups': [
            {'name': 'Livres', 'endpoints': [
                _ep('GET', '/api/livres/', 'list', 'Livre', response_schema={'results': 'list', 'titre': 'string'}),
                _ep('GET', '/api/livres/{id}/', 'retrieve', 'Livre'),
                _ep('POST', '/api/livres/', 'create', 'Livre', required_roles=['admins'],
                    request_schema={'titre': 'string'})]},
            {'name': 'Prets', 'endpoints': [
                _ep('GET', '/api/prets/', 'list', 'Pret'),
                _ep('POST', '/api/prets/', 'create', 'Pret', request_schema={'livre': 'int', 'note': 'string'},
                    description='Refusé si le livre a déjà un prêt ouvert ; voir GET /api/prets/.'),
                _ep('POST', '/api/prets/{pk}/rendre/', 'custom', 'Pret')]},
        ],
        'business_rules': [{'title': 'Un prêt ouvert par livre', 'kind': 'invariant', 'applies_to': 'Pret',
                            'description': 'Tenue par POST /api/prets/.', 'enforced_by': ['POST /api/prets/']}],
        'pages': [
            {'name': 'Catalogue', 'route': '/livres', 'layout': 'list',
             'components': [{'type': 'table', 'label': 'Livres', 'linked_model': 'Livre', 'fields': ['titre', 'id'],
                             'config': {'source': 'GET /api/livres/'}}]},
            {'name': 'Mes prêts', 'route': '/prets', 'layout': 'list',
             'components': [{'type': 'table', 'label': 'Prêts', 'linked_model': 'Pret', 'fields': ['statut', 'livre']}]},
        ],
    }


class CoherenceCroiseeTests(SimpleTestCase):

    def codes(self, spec) -> list[str]:
        return [a['code'] for a in coherence.avertissements(spec)]

    def avec(self, modif) -> list[dict]:
        spec = deepcopy(_coherente())
        modif(spec)
        return coherence.avertissements(spec)

    def assertSignale(self, modif, code, element=None):
        trouves = [a for a in self.avec(modif) if a['code'] == code]
        self.assertTrue(trouves, f'{code} attendu')
        if element is not None:
            self.assertIn(element, [a['element'] for a in trouves])
        for a in trouves:
            self.assertTrue(a['message'].strip())
        return trouves

    # ── Référence ─────────────────────────────────────────────────────────────

    def test_la_spec_coherente_ne_donne_rien(self):
        self.assertEqual(coherence.avertissements(_coherente()), [])

    def test_tout_code_emis_est_dans_la_liste_fermee(self):
        def tout_casser(s):
            s['data_models'][1]['states']['values'].append('perdu')
            s['data_models'][0]['fields'][1]['default'] = 'True'
            s['endpoint_groups'][0]['endpoints'].append(_ep('GET', '/api/livres/', 'list', 'Livre'))
            s['pages'][1]['route'] = '/livres'
        avert = self.avec(tout_casser)
        self.assertGreaterEqual(len(avert), 4)
        self.assertTrue({a['code'] for a in avert} <= set(coherence.CODES))

    def test_verifier_les_rend_avec_les_avertissements_existants(self):
        spec = _coherente()
        spec['data_models'][1]['states']['values'].append('perdu')
        res = conformite.verifier(spec)
        self.assertIn('etat_inatteignable', [a['code'] for a in res['avertissements']])
        # D7 : la cohérence n'empêche pas la construction.
        self.assertEqual(res['blocages'], [])

    def test_spec_vide_ou_mal_formee(self):
        for spec in ({}, {'data_models': 'x', 'endpoint_groups': [None, 3], 'pages': [{'components': 'x'}]}):
            with self.subTest(spec=spec):
                self.assertIsInstance(coherence.avertissements(spec), list)

    # ── Routes ────────────────────────────────────────────────────────────────

    def test_route_double_aux_noms_de_parametre_pres(self):
        self.assertSignale(lambda s: s['endpoint_groups'][1]['endpoints'].append(
            _ep('GET', '/api/livres/{pk}', 'retrieve', 'Livre')), 'route_double')

    def test_transition_par_une_route_absente(self):
        def modif(s):
            s['data_models'][1]['states']['transitions'][0]['action'] = 'POST /api/prets/{id}/retourner/'
        self.assertSignale(modif, 'reference_non_resolue', 'Pret')

    def test_transition_par_une_tache_absente(self):
        def modif(s):
            s['data_models'][1]['states']['transitions'][0]['action'] = 'job:relancer'
        self.assertSignale(modif, 'reference_non_resolue', 'Pret')

    def test_route_citee_en_texte_absente(self):
        def modif(s):
            s['endpoint_groups'][1]['endpoints'][1]['description'] = 'Voir DELETE /api/prets/{id}/.'
        self.assertSignale(modif, 'reference_non_resolue', 'POST /api/prets/')
        def page(s):
            s['pages'][0]['components'][0]['config'] = {'source': 'GET /api/catalogue/'}
        self.assertSignale(page, 'reference_non_resolue', 'Catalogue')

    def test_valeur_a_la_place_d_un_parametre_tient(self):
        def modif(s):
            s['pages'][0]['components'][0]['config'] = {'source': 'POST /api/prets/12/rendre/'}
        self.assertNotIn('reference_non_resolue', [a['code'] for a in self.avec(modif)])

    def test_regle_tenue_par_une_route_absente(self):
        def modif(s):
            s['business_rules'][0]['enforced_by'] = ['PUT /api/prets/']
        self.assertSignale(modif, 'reference_non_resolue')

    # ── Accès ─────────────────────────────────────────────────────────────────

    def test_acces_sans_route(self):
        def modif(s):
            s['data_models'][0]['access']['rules'].append({'action': 'delete', 'who': ['group:admins']})
        self.assertSignale(modif, 'acces_sans_route', 'Livre')

    def test_route_sans_acces(self):
        self.assertSignale(lambda s: s['endpoint_groups'][0]['endpoints'].append(
            _ep('DELETE', '/api/livres/{id}/', 'delete', 'Livre')), 'route_sans_acces', 'DELETE /api/livres/{id}/')

    def test_route_plus_large_que_l_acces(self):
        def modif(s):
            s['endpoint_groups'][0]['endpoints'][2]['required_roles'] = []
        self.assertSignale(modif, 'route_plus_large_que_acces', 'POST /api/livres/')

    def test_champ_masque_absent_et_portee_parent_sans_relation(self):
        def modif(s):
            s['data_models'][1]['access']['hidden_fields'] = [{'field': 'secret', 'unless': 'owner'}]
        self.assertSignale(modif, 'acces_champ_absent', 'Pret')
        def parent(s):
            s['data_models'][1]['access'] = {'scope': 'parent', 'rules': [{'action': 'read', 'who': ['owner']},
                                                                          {'action': 'create', 'who': ['member']}]}
        self.assertSignale(parent, 'portee_sans_champ', 'Pret')

    def test_le_champ_proprietaire_est_implicite(self):
        # owner_email n'est jamais déclaré comme champ : ni la contrainte ni la page ne doivent le signaler.
        def modif(s):
            s['pages'][1]['components'][0]['fields'].append('owner_email')
        self.assertEqual(self.avec(modif), [])

    # ── Cycle de vie ──────────────────────────────────────────────────────────

    def test_champ_d_etat_en_desaccord(self):
        def valeurs(s):
            s['data_models'][1]['fields'][0]['values'] = ['ouvert', 'rendu', 'perdu']
        self.assertSignale(valeurs, 'etat_incoherent', 'Pret.statut')
        def defaut(s):
            s['data_models'][1]['fields'][0]['default'] = 'rendu'
        self.assertSignale(defaut, 'etat_incoherent', 'Pret.statut')
        def absent(s):
            s['data_models'][1]['states']['field'] = 'etat'
        self.assertSignale(absent, 'etat_incoherent', 'Pret')

    def test_etat_inatteignable(self):
        def modif(s):
            s['data_models'][1]['states']['values'].append('perdu')
            s['data_models'][1]['fields'][0]['values'].append('perdu')
        self.assertSignale(modif, 'etat_inatteignable', 'Pret')

    def test_statut_modifiable_hors_transition(self):
        self.assertSignale(lambda s: s['endpoint_groups'][1]['endpoints'].append(
            _ep('PATCH', '/api/prets/{id}/', 'partial_update', 'Pret', request_schema={'statut': 'string'})),
            'statut_hors_transition', 'PATCH /api/prets/{id}/')

    def test_effet_sur_un_modele_absent(self):
        def modif(s):
            s['data_models'][1]['states']['transitions'][0]['side_effects'] = ['Amende:creer']
        self.assertSignale(modif, 'reference_non_resolue', 'Pret')

    # ── Contraintes et défauts ────────────────────────────────────────────────

    def test_contrainte_sur_un_champ_absent(self):
        def champ(s):
            s['data_models'][0]['constraints'][0]['fields'] = ['isbn']
        self.assertSignale(champ, 'contrainte_champ_absent', 'Livre.titre_unique')
        def condition(s):
            s['data_models'][1]['constraints'][0]['condition'] = "rendu_le is null"
        self.assertSignale(condition, 'contrainte_champ_absent', 'Pret.un_pret_ouvert')

    def test_contrainte_hors_enumeration(self):
        def modif(s):
            s['data_models'][1]['constraints'][0]['condition'] = "statut = 'en_cours'"
        self.assertSignale(modif, 'contrainte_valeur_hors_enum', 'Pret.un_pret_ouvert')

    def test_defauts_mal_ecrits(self):
        def enum(s):
            s['data_models'][1]['fields'][0]['default'] = 'ferme'
        self.assertIn('defaut_hors_enum', [a['code'] for a in self.avec(enum)])
        def booleen(s):
            s['data_models'][0]['fields'][1]['default'] = 'False'
        self.assertSignale(booleen, 'defaut_litteral_python', 'Livre.disponible')
        def json_(s):
            s['data_models'][0]['fields'].append({'name': 'meta', 'type': 'json', 'default': "{'a': True}"})
        self.assertSignale(json_, 'defaut_json_invalide', 'Livre.meta')
        def json_ok(s):
            s['data_models'][0]['fields'].append({'name': 'meta', 'type': 'json', 'default': '{"a": true}'})
        self.assertEqual(self.avec(json_ok), [])

    # ── Endpoints et pages ────────────────────────────────────────────────────

    def test_reponses_non_ecrites_regroupees_par_groupe(self):
        def modif(s):
            for e in s['endpoint_groups'][1]['endpoints']:
                e['response_schema'] = None
        trouves = self.assertSignale(modif, 'reponse_non_ecrite', 'Prets')
        self.assertEqual(len(trouves), 1)
        self.assertIn('3 route(s)', trouves[0]['message'])

    def test_schema_crud_hors_modele_et_crud_sans_modele(self):
        def hors(s):
            s['endpoint_groups'][1]['endpoints'][1]['request_schema']['penalite'] = 'decimal'
        self.assertSignale(hors, 'schema_crud_hors_modele', 'POST /api/prets/')
        def sans(s):
            s['endpoint_groups'][1]['endpoints'][0]['linked_model_name'] = None
        self.assertSignale(sans, 'crud_sans_modele', 'GET /api/prets/')

    def test_page_champ_hors_modele_et_route_double(self):
        def champ(s):
            s['pages'][0]['components'][0]['fields'].append('auteur')
        self.assertSignale(champ, 'page_champ_hors_modele', 'Catalogue')
        def double(s):
            s['pages'][1]['route'] = '/livres'
        self.assertSignale(double, 'page_route_double', '/livres')
