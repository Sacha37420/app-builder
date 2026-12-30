"""Tests backend d'app-builder — `python manage.py test`.

Un module par famille ; tout est réexporté ici pour que les noms de la feuille
de route restent valables (`python manage.py test api.tests.RemiseAuLabTests`).
Les modules ne s'appellent pas `test_*.py` : la découverte ne les charge qu'une
fois, par ce fichier.
"""
from .socle import *  # noqa: F401,F403
from .conformite import *  # noqa: F401,F403
from .coherence import *  # noqa: F401,F403
from .remise import *  # noqa: F401,F403
from .budget import *  # noqa: F401,F403
from .graphe import *  # noqa: F401,F403
from .coffre import *  # noqa: F401,F403
from .ia import *  # noqa: F401,F403
from .mcp import *  # noqa: F401,F403
from .metamodele import *  # noqa: F401,F403
from .operations import *  # noqa: F401,F403
from .strict import *  # noqa: F401,F403
from .lecture import *  # noqa: F401,F403
from .albert import *  # noqa: F401,F403
from .validite import *  # noqa: F401,F403
from .modal import *  # noqa: F401,F403
from .lab_ai_client import LabAITests, StatusViewTests  # noqa: F401 — client commun (copie de test_lab_ai.py du gabarit, v7)
from .enregistrer_ia import EnregistrerIaTests  # noqa: F401 — copie de test_enregistrer_ia.py du gabarit
# `test_lab_ai_identite.py` (contrat modal-ia I3 v7) garde le nom et le contenu EXACTS du gabarit :
# c'est le seul module `test_*.py` du paquet, la découverte le charge seule — ne pas l'importer ici
# (il serait joué deux fois).
from .direct import *  # noqa: F401,F403
