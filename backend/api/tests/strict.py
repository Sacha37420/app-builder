"""App Builder v3, étape 2 — fin des corrections silencieuses dans les opérations.

Une opération fautive est refusée avec ce qui est permis et une proposition ; la
tolérance (synonymes, clés alternatives) ne reste qu'aux anciens patchs.
"""
import json

from api import controle, patching
from api.ia.outils import EtatDuTour

from .operations import _AvecSpec, nomme, up

__all__ = ['ControleStrictTests', 'RetenueDesOperationsTests']


def champ(nom, data, modele='Produit'):
    return up('champ', nom, data, modele=modele)


class ControleStrictTests(_AvecSpec):

    def refus_details(self, ops):
        with self.assertRaises(patching.PatchRefuse) as r:
            self.essai(ops)
        return r.exception.erreurs, r.exception.details

    def test_type_de_champ_inconnu_refuse_avec_proposition(self):
        erreurs, details = self.refus_details([champ('total', {'type': 'monnaie'})])
        self.assertEqual(len(details), 1)
        d = details[0]
        self.assertEqual((d['operation'], d['cible'], d['chemin'], d['recu'], d['suggestion']),
                         (1, 'champ « total » de Produit', 'data.type', 'monnaie', 'decimal'))
        self.assertIn('string', d['attendu'])
        self.assertIn('proposition : decimal', erreurs[0])
        # Avant : `string` sans un mot. Un type proche par l'orthographe est proposé aussi.
        _, details = self.refus_details([champ('quand', {'type': 'datetme'})])
        self.assertEqual(details[0]['suggestion'], 'datetime')

    def test_on_delete_mal_ecrit_ne_devient_plus_une_cascade(self):
        op = up('relation', 'client', {'rel_type': 'FK', 'to_model': 'Produit', 'on_delete': 'SET_NUL'},
                modele='Commande')
        _, details = self.refus_details([op])
        self.assertEqual((details[0]['chemin'], details[0]['suggestion']), ('data.on_delete', 'SET_NULL'))
        op['data']['on_delete'] = 'SET_NULL'
        s = self.essai([op])
        rel = nomme(nomme(s['data_models'], 'Commande')['relationships'], 'client')
        self.assertEqual(rel['on_delete'], 'SET_NULL')

    def test_synonymes_refuses_avec_la_forme_canonique(self):
        cas = [
            (up('relation', 'r', {'rel_type': 'ForeignKey', 'to_model': 'Produit'}, modele='Commande'),
             'data.rel_type', 'FK'),
            (up('endpoint', 'GET /api/commandes/toutes/', {'operation': 'getall'}, groupe='Commandes'),
             'data.operation', 'list'),
            (champ('n', {'type': 'integer'}), 'data.type', 'int'),
            (up('page', 'Vitrine', {'layout': 'Liste'}), 'data.layout', 'list'),
        ]
        for op, chemin, suggestion in cas:
            with self.subTest(chemin=chemin):
                _, details = self.refus_details([op])
                self.assertEqual((details[0]['chemin'], details[0]['suggestion']), (chemin, suggestion))

    def test_listes_fermees_d_interface(self):
        _, details = self.refus_details([up('interaction', 'Toucher', {'type': 'tap'}, page='Vitrine')])
        self.assertEqual(details[0]['chemin'], 'data.type')
        self.assertIn('submit', details[0]['attendu'])
        s = self.essai([up('interaction', 'Valider', {'type': 'submit'}, page='Vitrine')])
        self.assertEqual(nomme(nomme(s['pages'], 'Vitrine')['interactions'], 'Valider')['type'], 'submit')
        _, details = self.refus_details([up('page', 'Vitrine', {'components': [{'type': 'grille'}]})])
        self.assertEqual(details[0]['chemin'], 'data.components[0].type')
        _, details = self.refus_details([up('endpoint', 'GET /api/x/', {'steps': [{'type': 'db_read'}]},
                                            groupe='Commandes')])
        self.assertEqual((details[0]['chemin'], details[0]['suggestion']), ('data.steps[0].type', 'db_query'))

    def test_cle_inconnue_refusee_avec_la_bonne_cle(self):
        _, details = self.refus_details([champ('nom2', {'type': 'string', 'maxLength': 80})])
        self.assertEqual((details[0]['chemin'], details[0]['suggestion']), ('data.maxLength', 'max_length'))
        _, details = self.refus_details([up('relation', 'r', {'target': 'Produit'}, modele='Commande')])
        self.assertEqual(details[0]['suggestion'], 'to_model')
        _, details = self.refus_details([{'op': 'upsert', 'target': {'type': 'modele', 'nom': 'X'}}])
        self.assertEqual(details[0]['suggestion'], 'cible')

    def test_valeur_mal_typee_refusee(self):
        # `"required": "false"` valait True : une chaîne non vide n'est pas False.
        _, details = self.refus_details([champ('note', {'type': 'int', 'required': 'false', 'min': '0'})])
        par_chemin = {d['chemin']: d for d in details}
        self.assertIs(par_chemin['data.required']['suggestion'], False)
        self.assertEqual(par_chemin['data.min']['suggestion'], 0)
        _, details = self.refus_details([up('page', 'Vitrine', {'service_names': 'CommandeService'})])
        self.assertEqual(details[0]['suggestion'], ['CommandeService'])

    def test_toutes_les_fautes_d_une_operation_d_un_coup(self):
        _, details = self.refus_details([champ('x', {'type': 'monnaie', 'unique': 'oui', 'taille': 3})])
        self.assertEqual({d['chemin'] for d in details}, {'data.type', 'data.unique', 'data.taille'})

    def test_modele_et_ses_champs_d_un_coup_chemin_nomme(self):
        _, details = self.refus_details([up('modele', 'Achat', {'fields': [
            {'name': 'total', 'type': 'money'}, {'name': 'date', 'type': 'date'}]})])
        self.assertEqual((details[0]['chemin'], details[0]['suggestion']), ('data.fields[total].type', 'decimal'))

    def test_ce_qui_se_fait_par_une_autre_operation(self):
        _, details = self.refus_details([up('groupe_endpoints', 'Commandes', {'endpoints': [
            {'method': 'GET', 'path': '/api/produits/'}]})])
        self.assertIn('une opération par route', details[0]['message'])
        _, details = self.refus_details([{'op': 'remove', 'cible': {'type': 'modele', 'nom': 'Produit'},
                                          'data': {'description': 'x'}}])
        self.assertIn('upsert', details[0]['message'])

    def test_nom_repete_dans_data(self):
        # Égal au nom de la cible : rien à corriger, accepté.
        s = self.essai([champ('code', {'name': 'code', 'type': 'string'})])
        self.assertIsNotNone(nomme(nomme(s['data_models'], 'Produit')['fields'], 'code'))
        # Différent : c'était un renommage déguisé.
        _, details = self.refus_details([champ('code', {'name': 'reference', 'type': 'string'})])
        self.assertIn('rename', details[0]['message'])

    def test_null_vaut_non_fourni(self):
        # Profil strict d'un modèle léger : toutes les clés présentes, les absentes à null.
        s = self.essai([champ('code', {'type': 'string', 'max_length': None, 'default': None, 'values': None})])
        f = nomme(nomme(s['data_models'], 'Produit')['fields'], 'code')
        self.assertNotIn('max_length', f)
        self.assertNotIn('default', f)

    def test_defaut_ecrit_en_json(self):
        s = self.essai([champ('actif', {'type': 'bool', 'default': True}),
                        champ('modules', {'type': 'json', 'default': {'stock': True, 'n': 2}}),
                        champ('etiquette', {'type': 'string', 'default': 'neuf'})])
        champs = nomme(s['data_models'], 'Produit')['fields']
        self.assertEqual(nomme(champs, 'actif')['default'], 'true')
        self.assertEqual(json.loads(nomme(champs, 'modules')['default']), {'stock': True, 'n': 2})
        self.assertEqual(nomme(champs, 'etiquette')['default'], 'neuf')

    def test_les_anciens_patchs_restent_tolerants(self):
        # Import ou ancien patch : les synonymes y sont encore traduits.
        apres = patching.fusionner(self.spec, {'data_models': [{'name': 'Produit', 'fields': [
            {'name': 'stock2', 'type': 'integer', 'default': False}]}]})
        f = nomme(nomme(apres['data_models'], 'Produit')['fields'], 'stock2')
        self.assertEqual((f['type'], f['default']), ('int', 'false'))

    def test_chaque_liste_fermee_couvre_le_typescript(self):
        # Les valeurs que le frontend sait afficher sont toutes acceptées.
        ts = {'interaction': ('click', 'form', 'navigation', 'display', 'other', 'drag', 'keyboard', 'timer',
                              'upload', 'realtime_event', 'submit'),
              'layout': ('list', 'detail', 'form', 'dashboard', 'mixed', 'canvas', 'wizard', 'settings')}
        self.assertTrue(set(ts['interaction']) <= set(controle.TYPES_D_INTERACTION))
        self.assertTrue(set(ts['layout']) <= set(patching.conformite.LAYOUTS))


class RetenueDesOperationsTests(_AvecSpec):

    def test_essayer_en_retenant_garde_les_valides(self):
        ops = [champ('a', {'type': 'string'}), champ('b', {'type': 'monnaie'}), champ('c', {'type': 'int'})]
        apres, retenues, erreurs, details = patching.essayer_en_retenant(self.spec, ops)
        self.assertEqual(retenues, [1, 3])
        self.assertEqual(len(erreurs), 1)
        self.assertTrue(erreurs[0].startswith('opération 2 '), erreurs)
        noms = {f['name'] for f in nomme(apres['data_models'], 'Produit')['fields']}
        self.assertTrue({'a', 'c'} <= noms)
        self.assertNotIn('b', noms)
        # Tout ou rien reste la règle de l'écriture en base.
        with self.assertRaises(patching.PatchRefuse):
            patching.essayer_operations(self.spec, ops)

    def test_boucle_ia_ne_fait_renvoyer_que_la_fautive(self):
        tour = EtatDuTour(self.spec)
        texte, erreur = tour.executer('proposer_operations', {'operations': [
            champ('a', {'type': 'string'}), champ('b', {'type': 'monnaie'}), champ('c', {'type': 'int'})]})
        self.assertTrue(erreur)
        r = json.loads(texte)
        self.assertEqual((r['error'], r['retenues']), ('refus_partiel', [1, 3]))
        self.assertIn('Renvoie seulement les opérations 2', r['consigne'])
        self.assertIn('proposition : decimal', r['detail'][0])
        self.assertEqual(len(tour.operations), 2)
        self.assertEqual(tour.echecs_consecutifs, 0)
        # Le modèle ne renvoie que l'opération corrigée ; elle est numérotée dans son propre appel.
        texte, erreur = tour.executer('proposer_operations', {'operations': [champ('b', {'type': 'decimal'})]})
        self.assertFalse(erreur, texte)
        self.assertEqual(len(tour.operations), 3)
        self.assertEqual(tour.erreurs, [])
        proposition = tour.proposition('v:x')
        self.assertEqual([o['cible']['nom'] for o in proposition['operations']], ['a', 'c', 'b'])
        # Et le lot entier passe l'essai tout-ou-rien de l'écriture.
        patching.essayer_operations(self.spec, proposition['operations'])

    def test_faute_dans_un_second_appel_renumerotee(self):
        tour = EtatDuTour(self.spec)
        tour.executer('proposer_operations', {'operations': [champ('a', {'type': 'string'})]})
        texte, _ = tour.executer('proposer_operations', {'operations': [
            champ('b', {'type': 'int'}), champ('c', {'type': 'flotant'})]})
        r = json.loads(texte)
        self.assertEqual(r['retenues'], [1])
        self.assertTrue(r['detail'][0].startswith('opération 2 (champ « c » de Produit)'), r['detail'])

    def test_rien_de_valide_compte_un_echec(self):
        tour = EtatDuTour(self.spec)
        texte, erreur = tour.executer('proposer_operations', {'operations': [champ('b', {'type': 'monnaie'})]})
        self.assertTrue(erreur)
        self.assertEqual(json.loads(texte)['retenues'], [])
        self.assertEqual(tour.echecs_consecutifs, 1)
