import { Injectable, inject, signal } from '@angular/core';
import { firstValueFrom } from 'rxjs';
import { BuilderApiService } from './builder-api.service';
import { KeycloakService } from './keycloak.service';
import { apiUrl } from './env';

/**
 * Lot 15 — « Concevoir avec Claude Code » (chantier claude-code-app-builder, contrat v2, I3 et I5).
 *
 * Au clic, dans cet ordre (I5) :
 *  1. `window.open('/lab-admin/concevoir/<id>', '_blank', 'noopener')`, en synchrone : lab-admin
 *     ouvre l'espace de travail du lab en mode conception (I4) ;
 *  2. création d'un jeton MCP personnel (`ecrire`, 1 jour, lié à la spec) ;
 *  3. remise de ce jeton au récepteur de l'espace (I3) : scrutation de
 *     `GET /ws/<uid>/_chat/api/app-builder-token` toutes les 2 s, 180 s au plus, puis `POST`.
 *
 * Le jeton ne vit que dans la fermeture de `run()` : jamais dans un signal, jamais dans le
 * stockage du navigateur ; oublié dès le `204`. Tout échec le révoque.
 *
 * Les appels vers `/ws/` passent par `fetch` directement, jamais par `HttpClient` : aucun
 * intercepteur ne peut y joindre le jeton Keycloak (et `/ws/` n'est pas dans `tokenBases()`).
 *
 * `window.open` avec `noopener` rend toujours `null` : un blocage de la fenêtre ne se distingue
 * pas d'une ouverture réussie. On s'en passe — la scrutation part de toute façon, la page offre
 * pendant l'attente un lien ordinaire vers lab-admin (un clic sur un lien n'est jamais bloqué),
 * et un délai dépassé révoque le jeton en citant la cause probable.
 */

export const UID_RE = /^[a-z][a-z0-9]{1,30}$/;
const POLL_MS = 2000;
const MAX_MS = 180_000;
const REQ_TIMEOUT_MS = 10_000;
const TOKEN_NAME = 'Conception dans le lab';

export type ConceptionPhase = 'idle' | 'waiting' | 'linked' | 'already' | 'timeout' | 'failed';

export interface ConceptionState {
  phase: ConceptionPhase;
  specId: number | null;
  /** Message fixe, affiché tel quel. */
  message: string;
  /** Lien vers la page de lab-admin, pour ouvrir l'onglet à la main s'il n'est pas venu. */
  labAdminUrl: string | null;
  /** Le jeton neuf n'a pas pu être révoqué : à faire dans la page « Intelligence artificielle ». */
  revokeFailed: boolean;
}

export const MESSAGES = {
  waiting: 'Ouverture de l\'espace… (jusqu\'à une minute)',
  linked: 'Relié : la conversation avec Claude s\'ouvre dans l\'autre onglet',
  already: 'Cet espace est déjà relié à cette spec',
  timeout: 'L\'espace de travail n\'a pas répondu à temps ; le jeton créé pour lui a été révoqué. '
    + 'Si aucun onglet lab-admin ne s\'est ouvert, autorisez l\'ouverture de fenêtres pour ce site, puis réessayez.',
  failed: 'L\'espace de travail a refusé le jeton ; il a été révoqué. Réessayez.',
  tokenFailed: 'Le jeton pour Claude Code n\'a pas pu être créé. Réessayez.',
  badUid: 'Votre identifiant ne permet pas d\'ouvrir un espace de travail du lab.',
  noSpec: 'Enregistrez d\'abord la spécification.',
  revokeFailed: 'Le jeton n\'a pas pu être révoqué : révoquez « Conception dans le lab » dans la page Intelligence artificielle.',
} as const;

const IDLE: ConceptionState = { phase: 'idle', specId: null, message: '', labAdminUrl: null, revokeFailed: false };

export function labAdminConcevoirUrl(specId: number): string {
  return `/lab-admin/concevoir/${specId}`;
}

export function receptorUrl(uid: string): string {
  return `/ws/${uid}/_chat/api/app-builder-token`;
}

type Lecture = 'pas_pret' | 'pret' | 'deja_relie';

/** Lecture d'une réponse du `GET` (tableau d'I3). Toute réponse non prévue : « pas prêt ». */
export function lireReponse(status: number, body: unknown, specId: number): Lecture {
  if (status !== 200 || !body || typeof body !== 'object') return 'pas_pret';
  const b = body as { mode?: unknown; spec_id?: unknown; set?: unknown };
  if (b.mode !== 'conception' || b.spec_id !== specId) return 'pas_pret';
  if (b.set === false) return 'pret';
  if (b.set === true) return 'deja_relie';
  return 'pas_pret';
}

@Injectable({ providedIn: 'root' })
export class ConceptionService {
  private api = inject(BuilderApiService);
  private kc = inject(KeycloakService);

  readonly state = signal<ConceptionState>({ ...IDLE });
  readonly busy = signal(false);

  /** Jeton neuf pas encore remis ni révoqué : révoqué au mieux si l'onglet se ferme. */
  private pendingId: number | null = null;

  constructor() {
    window.addEventListener('pagehide', () => this.revokeOnUnload());
  }

  dismiss(): void {
    if (!this.busy()) this.state.set({ ...IDLE });
  }

  /** À appeler DIRECTEMENT dans le gestionnaire de clic : `window.open` doit y rester synchrone. */
  start(specId: number | null): void {
    if (this.busy()) return;
    if (typeof specId !== 'number' || !Number.isInteger(specId) || specId < 1) {
      this.state.set({ ...IDLE, phase: 'failed', message: MESSAGES.noSpec });
      return;
    }
    const uid = this.kc.username;
    if (!UID_RE.test(uid)) {
      this.state.set({ ...IDLE, phase: 'failed', specId, message: MESSAGES.badUid });
      return;
    }
    // 1. Synchrone, avant tout `await` : sinon le navigateur bloque la fenêtre.
    const lien = labAdminConcevoirUrl(specId);
    window.open(lien, '_blank', 'noopener');
    this.busy.set(true);
    this.state.set({ ...IDLE, phase: 'waiting', specId, message: MESSAGES.waiting, labAdminUrl: lien });
    void this.run(specId, uid, lien).finally(() => this.busy.set(false));
  }

  private async run(specId: number, uid: string, lien: string): Promise<void> {
    // 2. Jeton neuf.
    let id: number;
    let token: string | null;
    try {
      const t = await firstValueFrom(this.api.createMcpToken({ name: TOKEN_NAME, scope: 'ecrire', days: 1, spec_id: specId }));
      if (typeof t?.id !== 'number') throw new Error('réponse');
      id = t.id;
      this.pendingId = id;
      if (typeof t.token !== 'string' || !t.token) {
        await this.finish(id, 'failed', MESSAGES.tokenFailed, specId, lien);
        return;
      }
      token = t.token;
    } catch {
      this.state.set({ ...IDLE, phase: 'failed', specId, message: MESSAGES.tokenFailed });
      return;
    }

    // 3. Scrutation du récepteur.
    const url = receptorUrl(uid);
    const deadline = Date.now() + MAX_MS;
    for (;;) {
      const reste = deadline - Date.now();
      if (reste <= 0) break;
      const r = await this.call(url, { method: 'GET' }, Math.min(REQ_TIMEOUT_MS, reste));
      const lecture = r ? lireReponse(r.status, await jsonOf(r), specId) : 'pas_pret';
      if (lecture === 'deja_relie') {
        token = null;
        await this.finish(id, 'already', MESSAGES.already, specId, lien);
        return;
      }
      if (lecture === 'pret') {
        const p = await this.call(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ token, spec_id: specId }),
        }, REQ_TIMEOUT_MS);
        token = null;                                    // oublié, quelle que soit la suite
        if (p?.status === 204) {
          this.pendingId = null;
          this.state.set({ ...IDLE, phase: 'linked', specId, message: MESSAGES.linked });
          return;
        }
        if (p?.status === 409) await this.finish(id, 'already', MESSAGES.already, specId, lien);
        else await this.finish(id, 'failed', MESSAGES.failed, specId, lien);
        return;
      }
      if (Date.now() + POLL_MS >= deadline) break;
      await sleep(POLL_MS);
    }
    token = null;
    await this.finish(id, 'timeout', MESSAGES.timeout, specId, lien);
  }

  /** Révoque le jeton neuf puis affiche l'issue. */
  private async finish(id: number, phase: ConceptionPhase, message: string, specId: number, lien: string): Promise<void> {
    let revokeFailed = false;
    try {
      await firstValueFrom(this.api.revokeMcpToken(id));
      this.pendingId = null;
    } catch {
      revokeFailed = true;
    }
    this.state.set({ phase, specId, message, labAdminUrl: phase === 'timeout' ? lien : null, revokeFailed });
  }

  /**
   * `fetch` même origine, sans en-tête `Authorization`, sans suivre de redirection.
   * Erreur réseau ou délai : `null` (lu « pas prêt » au GET, « échec » au POST).
   */
  private async call(url: string, init: RequestInit, timeoutMs: number): Promise<Response | null> {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeoutMs);
    try {
      return await fetch(url, { ...init, credentials: 'same-origin', redirect: 'manual', cache: 'no-store', signal: ctl.signal });
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  /** Onglet fermé pendant l'attente : révocation au mieux (`keepalive`), vers l'API d'App Builder seule. */
  private revokeOnUnload(): void {
    const id = this.pendingId;
    const kcToken = this.kc.getToken();
    if (id === null || !kcToken) return;
    this.pendingId = null;
    try {
      void fetch(`${apiUrl()}/api/mcp-tokens/${id}/`, {
        method: 'DELETE', keepalive: true, headers: { Authorization: `Bearer ${kcToken}` },
      }).catch(() => undefined);
    } catch { /* au mieux */ }
  }
}

async function jsonOf(r: Response): Promise<unknown> {
  try { return await r.json(); } catch { return null; }
}

function sleep(ms: number): Promise<void> {
  return new Promise(res => setTimeout(res, ms));
}
