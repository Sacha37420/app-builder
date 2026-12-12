"""Tests backend d'app-builder — `python manage.py test`.

Un module par famille ; tout est réexporté ici pour que les noms de la feuille
de route restent valables (`python manage.py test api.tests.RemiseAuLabTests`).
Les modules ne s'appellent pas `test_*.py` : la découverte ne les charge qu'une
fois, par ce fichier.
"""
from .socle import *  # noqa: F401,F403
from .conformite import *  # noqa: F401,F403
from .remise import *  # noqa: F401,F403
from .budget import *  # noqa: F401,F403
from .graphe import *  # noqa: F401,F403
from .coffre import *  # noqa: F401,F403
from .ia import *  # noqa: F401,F403
from .mcp import *  # noqa: F401,F403
from .metamodele import *  # noqa: F401,F403
from .operations import *  # noqa: F401,F403
from .lecture import *  # noqa: F401,F403
from .albert import *  # noqa: F401,F403
from .validite import *  # noqa: F401,F403
from .modal import *  # noqa: F401,F403
from .lab_ai_client import LabAITests  # noqa: F401 — client commun (copie du gabarit, F0)
from .enregistrer_ia import EnregistrerIaTests  # noqa: F401
