import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Observable, Subscription } from 'rxjs';
import { apiUrl } from './env';
import { EtatModele } from '../shared/etat-modele/etat-modele';
import {
  AppSpec, ChatMessage, AiProvider, PersistedChatMessage, PatchApplication, LabView, Livrables,
  ModelCatalogue, AiSettings, ChatContext, SpecGraph, ChatResponse, SpecOperation, OperationsApplied, OperationsTrial,
  McpToken, McpInfo, McpScope,
} from '../models/app-spec.model';

export interface AiKeysState { claude_key_configured: boolean; mistral_key_configured: boolean; albert_key_configured: boolean; }

/** Clés de la spec qui ne partent jamais vers l'IA : la conversation voyage dans `messages`. */
const HORS_ENVOI_IA = ['chat_history', 'created_at', 'updated_at', 'owner_email', 'version'];

function specPourIa(spec: AppSpec | null): Record<string, unknown> | null {
  if (!spec) return null;
  return Object.fromEntries(Object.entries(spec).filter(([cle]) => !HORS_ENVOI_IA.includes(cle)));
}

/** L'historique repart en texte seulement (I4) : jamais une proposition, des choix ni un appel d'outil. */
function messagesPourIa(messages: ChatMessage[]): { role: string; content: string }[] {
  return messages.map(m => ({ role: m.role, content: m.content }));
}

@Injectable({ providedIn: 'root' })
export class BuilderApiService {
  private http = inject(HttpClient);

  private get base(): string {
    return apiUrl();
  }

  listApps(): Observable<AppSpec[]> {
    return this.http.get<AppSpec[]>(`${this.base}/api/apps/`);
  }

  createApp(spec: Partial<AppSpec>): Observable<AppSpec> {
    return this.http.post<AppSpec>(`${this.base}/api/apps/`, specPourEcriture(spec));
  }

  /** La spec enregistrée ; porte `version` (I4) quand le serveur la fournit. */
  getApp(id: number): Observable<AppSpec> {
    return this.http.get<AppSpec>(`${this.base}/api/apps/${id}/`);
  }

  updateApp(id: number, spec: AppSpec): Observable<AppSpec> {
    return this.http.put<AppSpec>(`${this.base}/api/apps/${id}/`, specPourEcriture(spec));
  }

  /** La spec enregistrée vue du lab : prête ou non, blocages, empreinte. */
  getLab(id: number): Observable<LabView> {
    return this.http.get<LabView>(`${this.base}/api/apps/${id}/lab/`);
  }

  /** Ce qui serait remis au lab pour la spec enregistrée : cahier des charges et lots. */
  getLivrables(id: number): Observable<Livrables> {
    return this.http.get<Livrables>(`${this.base}/api/apps/${id}/livrables/`);
  }

  /** La spec enregistrée en graphe, à toutes les échelles (I6). */
  getGraph(id: number): Observable<SpecGraph> {
    return this.http.get<SpecGraph>(`${this.base}/api/apps/${id}/graph/`);
  }

  deleteApp(id: number): Observable<void> {
    return this.http.delete<void>(`${this.base}/api/apps/${id}/`);
  }

  /**
   * Un tour de conversation (I4). La spec est lue en base par le serveur (`app_id`) :
   * elle ne part jamais du navigateur.
   */
  chat(appId: number, messages: ChatMessage[], provider: AiProvider, model: string): Observable<ChatResponse> {
    // Aucune clé dans l'envoi : le serveur prend celle du coffre de l'utilisateur.
    return this.http.post<ChatResponse>(
      `${this.base}/api/chat/`,
      { app_id: appId, messages: messagesPourIa(messages), provider, model },
    );
  }

  /**
   * Un tour avec l'IA du lab : joué par le serveur en tâche de fond, suivi par des lectures courtes, sans
   * limite de durée (démarrage du modèle compris). Même réponse ou erreur que `chat()`. Se désabonner
   * abandonne le tour côté serveur. Une lecture perdue (réseau, veille) est refaite pendant 2 min.
   */
  chatDiffere(appId: number, messages: ChatMessage[], provider: AiProvider, model: string): Observable<ChatResponse> {
    return new Observable<ChatResponse>(sortie => {
      let url = '';
      let fini = false;
      let echecs = 0;
      let minuterie: ReturnType<typeof setTimeout> | undefined;
      let lecture: Subscription | undefined;
      const echouer = (e: HttpErrorResponse) => { fini = true; sortie.error(e); };
      const lire = () => {
        lecture = this.http.get<{ etat: string; statut: number; reponse: ChatResponse }>(url).subscribe({
          next: r => {
            echecs = 0;
            if (r.etat !== 'fini') { minuterie = setTimeout(lire, 2_000); return; }
            if (r.statut !== 200) { echouer(new HttpErrorResponse({ status: r.statut, error: r.reponse, url })); return; }
            fini = true;
            sortie.next(r.reponse);
            sortie.complete();
          },
          error: (e: HttpErrorResponse) => {
            if ((e.status === 0 || e.status >= 500) && ++echecs < 40) { minuterie = setTimeout(lire, 3_000); return; }
            echouer(e);
          },
        });
      };
      const envoi = this.http.post<{ tour: string }>(
        `${this.base}/api/chat/`,
        { app_id: appId, messages: messagesPourIa(messages), provider, model, differe: true },
      ).subscribe({
        next: r => { url = `${this.base}/api/chat/tours/${encodeURIComponent(r.tour)}/`; lire(); },
        error: echouer,
      });
      return () => {
        clearTimeout(minuterie);
        envoi.unsubscribe();
        lecture?.unsubscribe();
        if (url && !fini) this.http.delete(url).subscribe({ error: () => { /* le serveur abandonne seul */ } });
      };
    });
  }

  /** Où en est le modèle de l'IA du lab chez Modal (ne le réveille pas). */
  modelRuntime(): Observable<EtatModele> {
    return this.http.get<EtatModele>(`${this.base}/api/ai-runtime/`);
  }

  /** Applique une proposition (I4) ; 409 `version_perimee` si la spec a changé depuis. */
  applyOperations(id: number, operations: SpecOperation[], baseVersion: string): Observable<OperationsApplied> {
    return this.http.post<OperationsApplied>(
      `${this.base}/api/apps/${id}/operations/`, { operations, base_version: baseVersion },
    );
  }

  /** Essai à blanc d'une liste d'opérations : rien n'est écrit. */
  tryOperations(id: number, operations: SpecOperation[]): Observable<OperationsTrial> {
    return this.http.post<OperationsTrial>(`${this.base}/api/apps/${id}/operations/essai/`, { operations });
  }

  /** Coffre des clés d'API : seulement « configurée ou non », jamais la clé. */
  getAiKeys(): Observable<AiKeysState> {
    return this.http.get<AiKeysState>(`${this.base}/api/ai-keys/`);
  }

  /** Dépose (ou, chaîne vide, supprime) une clé dans le coffre. Réponse 204. */
  putAiKeys(keys: { claude_key?: string; mistral_key?: string; albert_key?: string }): Observable<void> {
    return this.http.put<void>(`${this.base}/api/ai-keys/`, keys);
  }

  /** Fournisseurs, état des clés (jamais la clé), modèles et préférences de l'appelant. */
  getAiSettings(): Observable<AiSettings> {
    return this.http.get<AiSettings>(`${this.base}/api/ai-settings/`);
  }

  /** Enregistre le fournisseur choisi et/ou le modèle choisi par fournisseur ; rend l'état complet. */
  putAiSettings(body: { provider?: AiProvider; models?: Partial<Record<AiProvider, string>> }): Observable<AiSettings> {
    return this.http.put<AiSettings>(`${this.base}/api/ai-settings/`, body);
  }

  /** Les modèles proposés, par fournisseur, et la fenêtre de chacun. */
  getModels(): Observable<ModelCatalogue> {
    return this.http.get<ModelCatalogue>(`${this.base}/api/models/`);
  }

  /**
   * La place qu'occuperait un envoi : aucun appel à une IA, aucune clé, aucun coût.
   * Route inchangée par le contrat : elle reçoit encore `app_spec` ; `app_id` est
   * joint pour un serveur qui mesure désormais la spec enregistrée.
   */
  estimateChat(
    appId: number | null,
    messages: ChatMessage[],
    appSpec: AppSpec | null,
    provider: AiProvider,
    model: string,
  ): Observable<{ context: ChatContext }> {
    return this.http.post<{ context: ChatContext }>(
      `${this.base}/api/chat/estimate/`,
      { app_id: appId, messages: messagesPourIa(messages), app_spec: specPourIa(appSpec), provider, model },
    );
  }

  saveChatHistory(id: number, history: PersistedChatMessage[]): Observable<{ ok: boolean }> {
    return this.http.patch<{ ok: boolean }>(`${this.base}/api/apps/${id}/chat/`, { chat_history: history });
  }

  undoPatch(id: number, applicationId: number): Observable<{ spec: AppSpec; application: PatchApplication }> {
    return this.http.post<{ spec: AppSpec; application: PatchApplication }>(
      `${this.base}/api/apps/${id}/patches/${applicationId}/undo/`, {},
    );
  }

  // ── Jetons MCP (I5) ─────────────────────────────────────────────────────────

  listMcpTokens(): Observable<McpToken[]> {
    return this.http.get<McpToken[]>(`${this.base}/api/mcp-tokens/`);
  }

  /** Le jeton complet (`token`) n'est rendu que par cette réponse. */
  createMcpToken(body: { name: string; scope: McpScope; spec_id?: number; days?: number }): Observable<McpToken> {
    return this.http.post<McpToken>(`${this.base}/api/mcp-tokens/`, body);
  }

  revokeMcpToken(id: number): Observable<void> {
    return this.http.delete<void>(`${this.base}/api/mcp-tokens/${id}/`);
  }

  getMcpInfo(): Observable<McpInfo> {
    return this.http.get<McpInfo>(`${this.base}/api/mcp/info/`);
  }
}

/** `version` est en lecture seule (I4) : il ne repart pas dans un enregistrement. */
function specPourEcriture<T extends Partial<AppSpec>>(spec: T): T {
  if (!('version' in spec)) return spec;
  const { version: _v, ...rest } = spec;
  return rest as T;
}
