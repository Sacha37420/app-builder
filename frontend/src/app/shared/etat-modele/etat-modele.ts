/**
 * État du modèle chez Modal (`GET /api/ai-runtime/`) : phrases et décision de réessayer.
 * Sans Angular : testé sous Node (`etat-modele.spec.ts`).
 */
export interface EtatModele {
  state: string | null;
  phase: string | null;
  since: string | null;
  error: string | null;
  error_code: string | null;
  checked_at: string | null;
  refreshing: boolean;
  /** Heure du serveur au moment de la réponse. */
  now: string;
}

export type Ton = 'neutre' | 'attente' | 'pret' | 'echec';
export interface Affichage { ton: Ton; titre: string; detail: string; }

/** Modal met quelques secondes à lancer un conteneur : un « planté » lu avant est celui d'avant l'envoi. */
export const DELAI_LANCEMENT_MS = 20_000;

const PHASES: Record<string, string> = {
  boot: 'préparation du conteneur',
  download: 'téléchargement du modèle',
  load: 'chargement du modèle sur le GPU',
};

const ECHECS: Record<string, string> = {
  gpu_memory: 'mémoire du GPU insuffisante pour ce modèle',
  model_files: 'fichiers du modèle introuvables ou refusés',
  startup_timeout: 'démarrage trop long, interrompu par Modal',
  engine_failed: "le moteur du modèle s'est arrêté",
};

const RELEVES: Record<string, string> = {
  credential_refused: 'Modal refuse votre jeton : remplacez-le dans oauth-hub, « Mes clés ».',
  not_configured: 'Aucun jeton Modal enregistré : déposez-le dans oauth-hub, « Mes clés ».',
  modal_unavailable: 'Modal ne répond pas.',
  timeout: 'Modal ne répond pas à temps.',
};

export function duree(depuis: string | null, maintenant: string): string {
  const ms = Date.parse(maintenant) - Date.parse(depuis ?? '');
  if (!Number.isFinite(ms) || ms < 0) return '';
  const s = Math.round(ms / 1000);
  return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, '0')} s`;
}

/** Le dernier démarrage a-t-il échoué ? */
export function enPanne(e: EtatModele | null): boolean {
  return !!e && (e.state === 'crashed' || (!!e.error && (e.state === 'starting' || e.state === 'pending')));
}

export function afficher(e: EtatModele | null): Affichage | null {
  if (!e) return null;
  // Activation, budget, droits : le bandeau <app-ai-status-banner> le dit déjà.
  if (e.error_code === 'not_ready' || e.error_code === 'not_allowed') return null;
  const echec = e.error ? ECHECS[e.error] ?? 'cause inconnue' : '';
  const temps = duree(e.since, e.now);
  switch (e.state) {
    case 'stopped':
      return { ton: 'neutre', titre: 'Modèle éteint', detail: 'Il démarre au premier message : comptez 3 à 4 minutes.' };
    case 'pending':
      return enPanne(e)
        ? { ton: 'echec', titre: 'Dernier démarrage en échec', detail: `${echec}. Modal réessaie.` }
        : { ton: 'attente', titre: "En attente d'un GPU", detail: 'Modal cherche une machine libre.' };
    case 'starting': {
      const phase = `${PHASES[e.phase ?? ''] ?? 'démarrage'}${temps ? `, depuis ${temps}` : ''}`;
      return enPanne(e)
        ? { ton: 'echec', titre: 'Dernier démarrage en échec', detail: `${echec}. Modal réessaie : ${phase}.` }
        : { ton: 'attente', titre: 'Le modèle démarre', detail: `${phase} (3 à 4 minutes en général).` };
    }
    case 'ready':
      return { ton: 'pret', titre: 'Modèle prêt', detail: "Il s'éteint après 2 minutes sans message." };
    case 'running':
      return { ton: 'attente', titre: 'Conteneur en marche', detail: temps ? `depuis ${temps}.` : '' };
    case 'crashed':
      return { ton: 'echec', titre: 'Le modèle a planté', detail: `${echec || 'cause inconnue'}.` };
  }
  if (e.refreshing) return { ton: 'neutre', titre: 'État du modèle', detail: 'lecture chez Modal…' };
  return { ton: 'neutre', titre: 'État du modèle inconnu', detail: RELEVES[e.error_code ?? ''] ?? "Modal n'a pas pu être interrogé." };
}

/** Le modèle attend-il encore d'être prêt ? */
export function demarre(e: EtatModele | null): boolean {
  return !!e && ['stopped', 'pending', 'starting', 'crashed'].includes(e.state ?? '');
}

/**
 * Le modèle a-t-il planté PENDANT cet envoi ? Attendre paierait alors du GPU pour retomber sur la même
 * panne. Un échec déjà connu à l'envoi (`erreurAvant`) ne compte pas : l'utilisateur a choisi de réessayer.
 */
export function plantePendant(e: EtatModele | null, erreurAvant: string | null, ageMs: number): boolean {
  if (!enPanne(e) || ageMs < DELAI_LANCEMENT_MS) return false;
  return e!.state === 'crashed' || !erreurAvant;
}
