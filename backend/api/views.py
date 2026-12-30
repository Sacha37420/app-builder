import logging
import time

import requests as http_requests  # noqa: F401 — gardé : des tests y vérifient qu'aucun appel ne part
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from . import budget, conformite, patching
from .ia import catalogue as catalogue_ia
from .ia import boucle, differe, direct, fournisseurs
from .lab_ai import LabAIError
from .models import AiKeyVault, AppSpec, PatchApplication
from .serializers import AppSpecSerializer

log = logging.getLogger(__name__)

# ── Vues ───────────────────────────────────────────────────────────────────────

class MeView(APIView):
    def get(self, request):
        return Response({
            'email':    request.user.email,
            'username': request.user.username,
            'groups':   request.user.claims.get('groups', []),
        })


class AppSpecListCreateView(generics.ListCreateAPIView):
    serializer_class = AppSpecSerializer

    def get_queryset(self):
        return AppSpec.objects.filter(owner_email=self.request.user.email)

    def perform_create(self, serializer):
        serializer.save(owner_email=self.request.user.email)


class AppSpecDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = AppSpecSerializer

    def get_queryset(self):
        return AppSpec.objects.filter(owner_email=self.request.user.email)

    def retrieve(self, request, *args, **kwargs):
        # `version` (I4) : lue ici, pas dans le sérialiseur — elle sert de
        # `base_version` aux opérations (409 si la spec a changé entre-temps).
        app = self.get_object()
        return Response({**self.get_serializer(app).data, 'version': patching.version_de(app)})


def _spec_de_l_appelant(request, pk):
    """La spec `pk` si elle appartient à l'appelant, sinon None (⇒ 404)."""
    try:
        return AppSpec.objects.get(pk=int(pk), owner_email=request.user.email)
    except (AppSpec.DoesNotExist, TypeError, ValueError):
        return None


_TROP_LONG = ("La spécification et la conversation dépassent ce que le modèle « {modele} » peut traiter "
              "(environ {total} jetons pour {disponible} disponibles). Choisissez un modèle à plus grande "
              "fenêtre, effacez la conversation, ou réduisez la spécification.")
_INTROUVABLE = {'error': 'Spécification introuvable.'}


def _preparer(donnees, spec: dict) -> dict:
    """Ce qui partirait vers le fournisseur pour cette demande, et ce que ça pèse.
    `spec` est lue EN BASE par l'appelant ; `app_spec` du corps n'est jamais lu."""
    donnees = donnees if isinstance(donnees, dict) else {}
    provider = budget.fournisseur(donnees.get('provider', 'claude'))
    model = donnees.get('model')
    model = (model.strip() or None) if isinstance(model, str) else None
    fiche = budget.modele(provider, model)
    tous = budget.nettoyer(donnees.get('messages'))
    if fiche.get('direct'):
        tous = direct.alleger(tous)
    vide = boucle.mesure(fiche, spec, [])
    place = vide['available_tokens'] - vide['system_tokens']
    messages, retires = budget.borner(tous, place)
    return {'provider': provider, 'model': fiche['id'], 'fiche': fiche, 'messages': messages,
            'context': boucle.mesure(fiche, spec, messages, retires)}


def _spec_de_la_demande(request):
    """(app, spec) d'après `app_id` du corps ; (None, None) si absente ou d'autrui."""
    donnees = request.data if isinstance(request.data, dict) else {}
    app = _spec_de_l_appelant(request, donnees.get('app_id'))
    return (app, patching.spec_de(app)) if app else (None, None)


class ModelsView(APIView):
    """GET /api/models/ — les modèles proposés et ce que chacun peut tenir."""

    def get(self, request):
        # Fournisseurs à catalogue dynamique (Albert) : liste lue chez eux avec la clé de
        # l'appelant, s'il en a une ; sinon la table prudente.
        dynamiques = {}
        for p, f in budget.FOURNISSEURS.items():
            if f.get('catalogue') == 'dynamique':
                cle = cle_du_coffre(request.user.email, p)
                if cle:
                    dynamiques[p] = catalogue_ia.modeles(p, cle)
        return Response(budget.catalogue(dynamiques))


class ChatEstimateView(APIView):
    """POST /api/chat/estimate/ — la place qu'occuperait un envoi, sans rien envoyer.
    Même corps que /api/chat/, sans clé d'API. Aucun appel à un fournisseur. Sans
    `app_id` : estimation pour une spec vide ; `app_id` d'autrui ou inconnu : 404."""

    def post(self, request):
        donnees = request.data if isinstance(request.data, dict) else {}
        if donnees.get('app_id') is None:
            spec = {}
        else:
            app, spec = _spec_de_la_demande(request)
            if app is None:
                return Response(_INTROUVABLE, status=status.HTTP_404_NOT_FOUND)
        return Response({'context': _preparer(request.data, spec)['context']})


# ── Coffre des clés d'API (contrat « failles », I3) ───────────────────────────

# Un champ de coffre par fournisseur à clé (`budget.FOURNISSEURS[...]['champ']`) ; `modal` n'en a pas.
_VAULT_FIELDS = {f['champ']: p for p, f in budget.FOURNISSEURS.items() if f.get('champ')}
_KEY_MAX_LEN = 512


def cle_du_coffre(email: str, provider: str) -> str:
    """La clé `provider` du compte `email`, '' si elle n'est pas configurée."""
    coffre = AiKeyVault.objects.filter(owner_email=email).first()
    if not coffre:
        return ''
    f = budget.FOURNISSEURS.get(provider)
    return (getattr(coffre, f['champ'], '') if f and f.get('champ') else '') or ''


class AiKeysView(APIView):
    """GET /api/ai-keys/ → {"<fournisseur>_key_configured": bool, …} (claude, mistral, albert)
    — jamais la valeur, ni un extrait.
    PUT /api/ai-keys/ {"claude_key": "…"}, {"mistral_key": "…"} et/ou {"albert_key": "…"} → 204 ;
    chaîne vide ⇒ la clé est supprimée ; champ absent ⇒ inchangée."""

    def get(self, request):
        coffre = AiKeyVault.objects.filter(owner_email=request.user.email).first()
        return Response({f'{champ}_configured': bool(coffre and getattr(coffre, champ))
                         for champ in _VAULT_FIELDS})

    def put(self, request):
        donnees = request.data if isinstance(request.data, dict) else None
        if not donnees:
            return Response({'error': 'Corps attendu : {"claude_key": "…"}, {"mistral_key": "…"} et/ou {"albert_key": "…"}.'},
                            status=status.HTTP_400_BAD_REQUEST)
        inconnus = sorted(set(donnees) - set(_VAULT_FIELDS))
        if inconnus:
            return Response({'error': f'Champ(s) inconnu(s) : {", ".join(inconnus)}.'},
                            status=status.HTTP_400_BAD_REQUEST)
        valeurs = {}
        for champ, valeur in donnees.items():
            if not isinstance(valeur, str):
                return Response({'error': f'{champ} : une chaîne est attendue.'}, status=status.HTTP_400_BAD_REQUEST)
            valeur = valeur.strip()
            if len(valeur) > _KEY_MAX_LEN or any(c.isspace() or not c.isprintable() for c in valeur):
                return Response({'error': f'{champ} : clé mal formée.'}, status=status.HTTP_400_BAD_REQUEST)
            if valeur.startswith('sk-ant-oat'):
                # Jeton d'abonnement Claude (`claude setup-token`) : les conditions d'Anthropic
                # interdisent à une application tierce de le stocker ou de s'en servir.
                return Response({'error': "Jeton d'abonnement Claude : utilisez-le dans Claude Code (par le MCP "
                                          "d'App Builder), pas ici. Ce coffre attend une clé d'API (sk-ant-api…).",
                                 'code': 'oauth_token_refused'}, status=status.HTTP_400_BAD_REQUEST)
            valeurs[champ] = valeur
        coffre, _ = AiKeyVault.objects.get_or_create(owner_email=request.user.email)
        for champ, valeur in valeurs.items():
            setattr(coffre, champ, valeur)
        coffre.save()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AiSettingsView(APIView):
    """GET /api/ai-settings/ — tout ce que la page « Intelligence artificielle » et le
    sélecteur du chat affichent, en un appel :
      {"providers": [{"id", "label", "help", "configured", "default_model", "models": [...]}],
       "preferences": {"provider": "...", "models": {"<fournisseur>": "<modèle>"}},
       "lot_budget_tokens": n}
    Jamais une clé ni un extrait de clé. `preferences.provider` : celui choisi, sinon le
    premier fournisseur qui a une clé, sinon `claude`.

    PUT /api/ai-settings/ {"provider"?: "...", "models"?: {"<fournisseur>": "<modèle>"}} → 200,
    même forme que GET. Fournisseur inconnu, modèle hors de la liste proposée à l'appelant
    pour ce fournisseur : 400, rien n'est écrit. Les clés se règlent par /api/ai-keys/."""

    def _modeles(self, email: str) -> dict:
        resultat = {}
        for p, f in budget.FOURNISSEURS.items():
            cle = cle_du_coffre(email, p) if f.get('catalogue') == 'dynamique' else ''
            resultat[p] = catalogue_ia.modeles(p, cle) if cle else budget.modeles_fixes(p)
        return resultat

    def _etat(self, email: str, modeles: dict | None = None) -> dict:
        modeles = modeles or self._modeles(email)
        coffre = AiKeyVault.objects.filter(owner_email=email).first()
        # `modal` : rien au coffre ; « configuré » veut dire « proposé » — c'est oauth-hub qui dit,
        # au premier appel, si l'IA est activée pour ce compte (ai_not_ready + lien sinon).
        configures = {p: (bool(coffre and getattr(coffre, f['champ'])) if f.get('champ') else True)
                      for p, f in budget.FOURNISSEURS.items()}
        choisis = coffre.preferred_models if coffre and isinstance(coffre.preferred_models, dict) else {}
        par_fournisseur = {}
        for p in budget.FOURNISSEURS:
            ids = {m['id'] for m in modeles[p]}
            m = choisis.get(p)
            par_fournisseur[p] = m if isinstance(m, str) and m in ids else budget.MODELE_PAR_DEFAUT[p]
        prefere = coffre.preferred_provider if coffre else ''
        if not budget.fournisseur_existe(prefere):
            # Choix par défaut inchangé : le premier fournisseur dont une clé est au coffre.
            prefere = next((p for p, ok in configures.items() if ok and budget.avec_cle(p)), 'claude')
        fournisseurs_ = []
        for p, f in budget.FOURNISSEURS.items():
            ligne = {'id': p, 'label': f['label'], 'help': f['aide'], 'configured': configures[p],
                     'default_model': budget.MODELE_PAR_DEFAUT[p], 'models': modeles[p]}
            if not f.get('champ'):
                # Lien vers « Mes IA » d'oauth-hub, tel que le client commun le calcule (I3 v7).
                ligne.update(key_required=False, manage_url=LabAIError('not_ready').manage_url)
            fournisseurs_.append(ligne)
        return {
            'providers': fournisseurs_,
            'preferences': {'provider': prefere, 'models': par_fournisseur},
            'lot_budget_tokens': budget.LOT_BUDGET_JETONS,
        }

    def get(self, request):
        return Response(self._etat(request.user.email))

    def put(self, request):
        donnees = request.data if isinstance(request.data, dict) else None
        if not donnees or set(donnees) - {'provider', 'models'}:
            return Response({'error': 'Corps attendu : {"provider": "…"} et/ou {"models": {"<fournisseur>": "<modèle>"}}.'},
                            status=status.HTTP_400_BAD_REQUEST)
        modeles = self._modeles(request.user.email)
        provider = donnees.get('provider')
        if 'provider' in donnees and not budget.fournisseur_existe(provider):
            return Response({'error': 'Fournisseur inconnu.'}, status=status.HTTP_400_BAD_REQUEST)
        choix = donnees.get('models', {})
        if not isinstance(choix, dict):
            return Response({'error': 'models : un objet {"<fournisseur>": "<modèle>"} est attendu.'},
                            status=status.HTTP_400_BAD_REQUEST)
        for p, m in choix.items():
            if not budget.fournisseur_existe(p):
                return Response({'error': 'Fournisseur inconnu.'}, status=status.HTTP_400_BAD_REQUEST)
            if not isinstance(m, str) or m not in {x['id'] for x in modeles[p]}:
                return Response({'error': f'Modèle non proposé pour {budget.FOURNISSEURS[p]["label"]}.'},
                                status=status.HTTP_400_BAD_REQUEST)
        coffre, _ = AiKeyVault.objects.get_or_create(owner_email=request.user.email)
        if 'provider' in donnees:
            coffre.preferred_provider = provider
        if choix:
            actuels = coffre.preferred_models if isinstance(coffre.preferred_models, dict) else {}
            coffre.preferred_models = {**actuels, **choix}
        coffre.save()
        return Response(self._etat(request.user.email, modeles))


def _erreur_ia(exc: LabAIError) -> Response:
    """Forme uniforme d'un échec de l'IA du lab (contrat modal-ia I3 v7) — jamais 500.
    Mince enveloppe de `LabAIError.as_dict()` : phrase, lien, texte du lien et état viennent
    tous du client commun, jamais d'ici."""
    return Response(exc.as_dict(), status=exc.status)


class AIChatView(APIView):
    """POST /api/chat/ — un tour de conversation avec outils (I4).

    La spec est lue EN BASE (`app_id`, spec de l'appelant, sinon 404) ; `app_spec`
    du corps est ignoré. La clé est celle du coffre de l'appelant (`/api/ai-keys/`) ;
    un `api_key` du corps est ignoré. Moteur `modal` (contrat modal-ia I5) : aucune clé au
    coffre, la clé de l'environnement Modal de l'appelant est remise par oauth-hub à chaque
    appel ; un échec rend `LabAIError.as_dict()` (I3 v7 : `code`, `detail`, `manage_url`?, `manage_label`?, `state`?). Les opérations proposées ne sont jamais
    appliquées ici : l'utilisateur les applique (`POST /api/apps/<id>/operations/`)."""

    def post(self, request):
        debut = time.monotonic()
        app, spec = _spec_de_la_demande(request)
        if app is None:
            return Response(_INTROUVABLE, status=status.HTTP_404_NOT_FOUND)
        envoi = _preparer(request.data, spec)
        provider, fiche, messages, contexte = envoi['provider'], envoi['fiche'], envoi['messages'], envoi['context']
        if budget.avec_cle(provider):
            api_key = cle_du_coffre(request.user.email, provider)
        else:
            # IA du lab (I5) : pas de clé au coffre ; c'est le jeton de l'utilisateur qui obtient,
            # à chaque appel, la clé de SON environnement Modal (api/ia/modal.py).
            api_key = request.auth if isinstance(request.auth, str) else ''
            if not api_key:
                return _erreur_ia(LabAIError('not_allowed'))
        # Journal : des comptes, jamais de contenu (ni spec, ni message, ni clé).
        log.info('Chat : spec=%s provider=%s modèle=%s messages=%d jetons≈%d/%d', app.pk, provider, fiche['id'],
                 len(messages), contexte['estimated_tokens'], contexte['available_tokens'])
        if not api_key:
            return Response(
                {'error': f'Clé {budget.FOURNISSEURS[provider]["label"]} non configurée : enregistrez-la sur la page '
                          '« Intelligence artificielle ».',
                 'code': 'key_not_configured'},
                status=status.HTTP_400_BAD_REQUEST)
        if not messages:
            return Response({'error': 'Aucun message à envoyer.', 'context': contexte},
                            status=status.HTTP_400_BAD_REQUEST)
        trop_long = Response(
            {'error': _TROP_LONG.format(modele=contexte['model'], total=contexte['estimated_tokens'],
                                        disponible=max(contexte['available_tokens'], 0)),
             'code': 'context_too_large', 'context': contexte},
            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        # Refus AVANT l'appel : une requête qui ne tient pas est perdue d'avance.
        if not contexte['fits']:
            return trop_long
        version = patching.version_de(app)

        def jouer(suivi=None):
            reponse = self._jouer(provider, fiche, contexte, trop_long, cle=api_key, spec=spec, messages=messages,
                                  base_version=version, debut=debut, suivi=suivi)
            return reponse.status_code, reponse.data

        # IA du lab, à la demande de l'interface : en tâche de fond, sans limite de durée (api/ia/differe.py).
        if request.data.get('differe') is True and not budget.avec_cle(provider):
            suivi = differe.lancer(request.user.email, api_key, jouer)
            if suivi is None:
                return _erreur_ia(LabAIError('unavailable'))
            return Response({'tour': suivi.id}, status=status.HTTP_202_ACCEPTED)
        statut, corps = jouer()
        return Response(corps, status=statut)

    @staticmethod
    def _jouer(provider, fiche, contexte, trop_long, **demande) -> Response:
        try:
            tour = boucle.tour(fiche=fiche, **demande)
        except fournisseurs.ErreurFournisseur as exc:
            if exc.depassement:
                return trop_long
            log.warning('Chat : fournisseur %s en échec (%d).', provider, exc.statut)
            return Response({'error': exc.message}, status=exc.statut)
        except LabAIError as exc:
            log.warning('Chat : IA du lab en échec (%s).', exc.code)
            return _erreur_ia(exc)
        contexte = {**contexte, 'tool_results_tokens': tour['tool_results_tokens']}
        return Response({'content': tour['content'], 'provider': provider, 'model': fiche['id'],
                         'choices': tour['choices'], 'proposal': tour['proposal'],
                         'truncated': tour['truncated'], 'context': contexte, 'usage': tour['usage']})


class ChatTourView(APIView):
    """GET|DELETE /api/chat/tours/<id>/ — suivre ou abandonner un tour en tâche de fond (api/ia/differe.py)."""

    def get(self, request, tour: str):
        suivi = differe.lire(tour, request.user.email, request.auth)
        if suivi is None:
            return Response({'error': 'Réponse perdue : le serveur a redémarré.', 'code': 'tour_perdu'},
                            status=status.HTTP_404_NOT_FOUND)
        if suivi.resultat is None:
            corps = {'etat': 'en_cours'}
        else:
            corps = {'etat': 'fini', 'statut': suivi.resultat[0], 'reponse': suivi.resultat[1]}
        reponse = Response(corps)
        reponse['Cache-Control'] = 'no-store'
        return reponse

    def delete(self, request, tour: str):
        differe.annuler(tour, request.user.email)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AppSpecChatHistoryView(APIView):
    """PATCH /api/apps/<id>/chat/ {"chat_history": [...]} — une liste, sinon 400."""

    def patch(self, request, pk):
        app = _spec_de_l_appelant(request, pk)
        if app is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        donnees = request.data if isinstance(request.data, dict) else {}
        historique = donnees.get('chat_history', [])
        if not isinstance(historique, list):
            return Response({'error': 'chat_history : une liste est attendue.'}, status=status.HTTP_400_BAD_REQUEST)
        app.chat_history = historique
        app.save(update_fields=['chat_history'])
        return Response({'ok': True})


def _operations_du_corps(request):
    donnees = request.data if isinstance(request.data, dict) else {}
    operations = donnees.get('operations')
    if (not isinstance(operations, list) or not operations or len(operations) > 200
            or not all(isinstance(o, dict) for o in operations)):
        return None, donnees
    return operations, donnees


class AppSpecOperationsView(APIView):
    """POST /api/apps/<id>/operations/ {"operations": [...], "base_version": "v:…"} — applique (I4).
    Tout ou rien ; 409 `version_perimee` si la spec a changé depuis `base_version`."""

    def post(self, request, pk):
        app = _spec_de_l_appelant(request, pk)
        if app is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        operations, donnees = _operations_du_corps(request)
        if operations is None:
            return Response({'error': 'Corps attendu : {"operations": [...], "base_version": "v:…"}.',
                             'erreurs': ['operations : une liste non vide d’objets est attendue.']},
                            status=status.HTTP_400_BAD_REQUEST)
        base = donnees.get('base_version')
        if not isinstance(base, str) or not base:
            return Response({'error': 'Corps attendu : {"operations": [...], "base_version": "v:…"}.',
                             'erreurs': ['base_version : la version lue (GET /api/apps/<id>/) est attendue.']},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            application = patching.appliquer_operations(app, operations, base)
        except patching.VersionPerimee:
            app.refresh_from_db()
            return Response({'error': 'La spécification a changé depuis cette proposition : relisez-la.',
                             'code': 'version_perimee', 'version': patching.version_de(app)},
                            status=status.HTTP_409_CONFLICT)
        except patching.PatchRefuse as refus:
            return Response({'error': 'Opérations refusées — la spécification n’a pas été modifiée.',
                             'erreurs': list(refus.erreurs), 'details': refus.details}, status=status.HTTP_400_BAD_REQUEST)
        app.refresh_from_db()
        return Response({'application': _application(application), 'version': patching.version_de(app),
                         'spec': AppSpecSerializer(app).data})


class AppSpecOperationsEssaiView(APIView):
    """POST /api/apps/<id>/operations/essai/ {"operations": [...]} — essai à blanc, rien d'écrit (I4)."""

    def post(self, request, pk):
        app = _spec_de_l_appelant(request, pk)
        if app is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        operations, _ = _operations_du_corps(request)
        if operations is None:
            return Response({'ok': False, 'erreurs': ['operations : une liste non vide d’objets est attendue.'],
                             'resume': None})
        avant = patching.spec_de(app)
        try:
            apres = patching.essayer_operations(avant, operations)
        except patching.PatchRefuse as refus:
            return Response({'ok': False, 'erreurs': list(refus.erreurs), 'details': refus.details, 'resume': None})
        return Response({'ok': True, 'erreurs': [], 'resume': patching.resume_operations(avant, operations, apres)})


class AppSpecPatchView(APIView):
    """POST /api/apps/<id>/patch/ — applique un patch IA à la spec en base.

    Tout ou rien : un patch refusé (illisible, référence vers un élément
    absent, valeur invalide) laisse la spec intacte et dit pourquoi.
    """

    def post(self, request, pk):
        try:
            app = AppSpec.objects.get(pk=pk, owner_email=request.user.email)
        except AppSpec.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        # Corps qui n'est pas un objet JSON (liste, nombre…) : refus, pas une erreur 500.
        donnees = request.data if isinstance(request.data, dict) else {}
        mode = donnees.get('mode', 'merge')
        try:
            application = patching.appliquer(app, donnees.get('patch'), mode)
        except patching.PatchRefuse as refus:
            return Response({'error': 'Patch refusé — la spécification n\'a pas été modifiée.',
                             'details': refus.erreurs}, status=status.HTTP_400_BAD_REQUEST)
        app.refresh_from_db()
        return Response({'spec': AppSpecSerializer(app).data, 'application': _application(application)})


def _application(a: PatchApplication) -> dict:
    return {'id': a.pk, 'mode': a.mode, 'summary': a.summary,
            'created_at': a.created_at, 'undone_at': a.undone_at}


class AppSpecPatchHistoryView(APIView):
    """GET /api/apps/<id>/patches/ — patchs appliqués, du plus récent au plus ancien."""

    def get(self, request, pk):
        try:
            app = AppSpec.objects.get(pk=pk, owner_email=request.user.email)
        except AppSpec.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response([_application(a) for a in app.patch_applications.all()])


class AppSpecPatchUndoView(APIView):
    """POST /api/apps/<id>/patches/<n>/undo/ — rend la spec d'avant le dernier patch."""

    def post(self, request, pk, application_pk):
        try:
            application = PatchApplication.objects.get(
                pk=application_pk, app_id=pk, app__owner_email=request.user.email)
        except PatchApplication.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        try:
            patching.annuler(application)
        except patching.AnnulationImpossible as exc:
            return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
        except patching.PatchRefuse as refus:
            return Response({'error': 'Annulation impossible.', 'details': refus.erreurs},
                            status=status.HTTP_400_BAD_REQUEST)
        application.refresh_from_db()
        return Response({'spec': AppSpecSerializer(application.app).data,
                         'application': _application(application)})


class AppSpecLabView(APIView):
    """GET /api/apps/<id>/lab/ — la spécification vue du lab : est-elle prête à
    être construite, sinon pourquoi, et ce qu'elle occupera une fois créée."""

    def get(self, request, pk):
        try:
            app = AppSpec.objects.get(pk=pk, owner_email=request.user.email)
        except AppSpec.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        spec = patching.spec_de(app)
        blocages = conformite.blocages(spec)
        return Response({'ready': not blocages, 'blockers': blocages,
                         'footprint': conformite.empreinte(spec)})
