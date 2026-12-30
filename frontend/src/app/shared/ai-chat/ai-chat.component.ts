import { Component, inject, signal, computed, effect, untracked, ViewChild, ElementRef, AfterViewChecked, OnInit, OnDestroy } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { HttpErrorResponse } from '@angular/common/http';
import { BuilderApiService } from '../../core/builder-api.service';
import { BuilderStateService } from '../../core/builder-state.service';
import { AiSettingsService } from '../../core/ai-settings.service';
import { Subscription, switchMap } from 'rxjs';
import {
  AiProvider, ChatContext, ChatMessage, ChatUsage, PersistedChatMessage, ProposalState,
} from '../../models/app-spec.model';
import { messageHttp } from '../../core/http-error';
import { AiErrorComponent } from '../lab-ai/ai-error.component';
import { EtatModele, afficher, demarre, plantePendant } from '../etat-modele/etat-modele';
import { AiStatusBannerComponent } from '../lab-ai/ai-status-banner.component';

type DisplayMessage = PersistedChatMessage;

interface ModelOption { id: string; label: string; tools?: boolean; }

/** Ce que l'agent sait d'une de ses propositions au tour suivant : du texte, jamais les opérations. */
const ETAT_POUR_IA: Record<ProposalState, string> = {
  proposed: 'proposition non appliquée',
  applied: "proposition appliquée par l'utilisateur",
  undone: "proposition appliquée puis annulée par l'utilisateur",
  stale: 'proposition périmée : la spécification a changé avant son application',
  refused: 'proposition refusée par le serveur',
};

type EtatJauge = 'normal' | 'attention' | 'alerte';

/** Délai d'anti-rebond de l'estimation du contexte. */
const DELAI_ESTIMATION_MS = 600;

const nombre = (n: number): string => n.toLocaleString('fr-FR');

const STARTER_PROMPTS = [
  'Je veux une app de gestion de stock avec tableau de bord et alertes de seuil',
  'Je veux un outil de suivi de tâches pour une petite équipe',
  'Je veux un site e-commerce avec catalogue, panier et commandes',
  'Je veux une app de réservation (créneaux, clients, confirmations)',
];

@Component({
  selector: 'app-ai-chat',
  standalone: true,
  imports: [FormsModule, RouterLink, AiStatusBannerComponent, AiErrorComponent],
  templateUrl: './ai-chat.component.html',
  styleUrl: './ai-chat.component.scss',
})
export class AiChatComponent implements AfterViewChecked, OnInit, OnDestroy {
  @ViewChild('messagesEl')  messagesEl?:  ElementRef<HTMLDivElement>;
  @ViewChild('chatInputEl') chatInputEl?: ElementRef<HTMLTextAreaElement>;

  private api = inject(BuilderApiService);
  state = inject(BuilderStateService);

  messages    = signal<DisplayMessage[]>([]);
  inputText   = signal('');
  loading     = signal(false);
  patchBusy   = signal(false);
  error       = signal('');
  /** Erreur `ai_*` de l'IA du lab (corps `LabAIError.as_dict()`, contrat modal-ia I3 v7) : rendue par
   *  `<app-ai-error>`, phrase ET texte du lien venant du backend — aucun libellé de lien écrit ici. */
  aiError     = signal<unknown>(null);
  showSettings  = signal(false);

  /** État du modèle de l'IA du lab chez Modal : relevé à l'ouverture, puis suivi pendant un envoi. */
  etatModele = signal<EtatModele | null>(null);
  readonly etatAffiche = computed(() => (this.provider() === 'modal' ? afficher(this.etatModele()) : null));
  /** Un envoi attend que le modèle soit prêt. */
  readonly attenteModele = computed(() => this.loading() && this.provider() === 'modal' && demarre(this.etatModele()));
  private envoi?: Subscription;
  private releve?: Subscription;
  private minuterieReleve?: ReturnType<typeof setTimeout>;

  /** Réglages de l'IA (fournisseurs, clés configurées ou non, préférences) : serveur, partagés avec la page /ia. */
  ai = inject(AiSettingsService);
  readonly provider = computed<AiProvider>(() => this.ai.provider());
  prefSaving  = signal(false);
  prefMessage = signal('');

  // State pour les choix du dernier message assistant
  selectedChoices = signal<Set<string>>(new Set());

  readonly starters      = STARTER_PROMPTS;

  // Mesure du contexte : dernière réponse de /api/chat/ ou dernière estimation.
  contexte     = signal<ChatContext | null>(null);
  /** Consommation du dernier tour (I4 `usage`). */
  usage        = signal<ChatUsage | null>(null);
  readonly depasse = computed(() => this.contexte()?.fits === false);
  readonly jauge = computed(() => {
    const c = this.contexte();
    if (!c) return null;
    const etat: EtatJauge = c.ratio >= 1 || !c.fits ? 'alerte' : c.ratio >= 0.7 ? 'attention' : 'normal';
    const max = Math.max(c.available_tokens, 1);
    const pourcent = (c.ratio * 100).toLocaleString('fr-FR', { maximumFractionDigits: 1 });
    const modele = this.ai.modelsOf(c.provider).find(m => m.id === c.model);
    return {
      etat,
      mot: { normal: '✓ À l\'aise', attention: '⚠ Presque plein', alerte: '⛔ Trop long' }[etat],
      max,
      now: Math.min(Math.max(c.estimated_tokens, 0), max),
      largeur: Math.min(Math.max(c.ratio, 0), 1) * 100,
      texte: `≈ ${nombre(c.estimated_tokens)} / ${nombre(Math.max(c.available_tokens, 0))} jetons (${pourcent} %) — ${modele ? modele.label.split(' — ')[0] : c.model}`,
    };
  });
  readonly nombre = nombre;

  private shouldScroll = false;
  private sessionEnvoi = -1;
  private texteEnvoye = '';
  private debutEnvoi = 0;
  private erreurAvant: string | null = null;
  /** Numéro de la mesure la plus récente : une réponse d'estimation plus ancienne est ignorée. */
  private mesureSeq = 0;

  constructor() {
    // Recharge le chat depuis le state (lui-même alimenté par le backend) à chaque changement de spec
    effect(() => {
      const _sid = this.state.specSessionId();
      if (_sid !== this.sessionEnvoi) this.abandonner();   // une autre spec : la réponse n'y a pas sa place
      this.messages.set(this.state.chatHistory() as DisplayMessage[]);
      this.error.set(''); this.aiError.set(null);
      this.selectedChoices.set(new Set());
    });

    // IA du lab choisie : un premier relevé dit si le modèle est éteint, prêt ou en panne.
    effect(() => {
      if (this.provider() === 'modal') untracked(() => this.relever());
    });

    // Estime le contexte dès que change ce qui partirait : spec, fournisseur, modèle, messages, brouillon.
    effect(onCleanup => {
      const spec = this.state.spec();
      const provider = this.provider();
      const model = this.ai.model();
      const brouillon = this.inputText().trim();
      const envoi: ChatMessage[] = brouillon
        ? [...this.messages(), { role: 'user', content: brouillon }]
        : this.messages();
      const appId = this.state.savedId();
      const seq = ++this.mesureSeq;
      let appel: Subscription | undefined;
      const minuterie = setTimeout(() => {
        appel = this.api.estimateChat(appId, this.historyForAi(envoi), spec, provider, model).subscribe({
          next: res => { if (seq === this.mesureSeq && res?.context) this.contexte.set(res.context); },
          error: () => { /* la jauge garde sa dernière mesure ; le serveur reste juge à l'envoi */ },
        });
      }, DELAI_ESTIMATION_MS);
      onCleanup(() => { clearTimeout(minuterie); appel?.unsubscribe(); });
    });
  }

  ngOnInit(): void {
    this.ai.load();
  }

  ngOnDestroy(): void {
    this.abandonner();
    clearTimeout(this.minuterieReleve);
    this.releve?.unsubscribe();
  }

  // ── État du modèle chez Modal ──────────────────────────────────────────────

  /** Un relevé, puis le suivant tant qu'il se rafraîchit ou qu'un envoi attend une réponse. */
  private relever(): void {
    clearTimeout(this.minuterieReleve);
    this.releve?.unsubscribe();
    this.releve = this.api.modelRuntime().subscribe({
      next: e => {
        this.etatModele.set(e);
        if (this.loading() && plantePendant(e, this.erreurAvant, Date.now() - this.debutEnvoi)) {
          this.arreterAttente();
          this.error.set('Le modèle a planté au démarrage (cause en tête du chat) : envoi arrêté, votre message est dans la saisie.');
        }
        this.releverPlusTard(e.refreshing ? 3_000 : 8_000, e.refreshing);
      },
      error: () => this.releverPlusTard(8_000, false),   // l'état est un confort : le chat continue sans
    });
  }

  private releverPlusTard(delai: number, enCours: boolean): void {
    if (this.provider() !== 'modal' || !(enCours || this.loading())) return;
    this.minuterieReleve = setTimeout(() => this.relever(), delai);
  }

  /** Arrête l'envoi en cours, côté serveur compris. */
  private abandonner(): void {
    this.envoi?.unsubscribe();
    this.envoi = undefined;
    this.loading.set(false);
  }

  /** Bouton « Arrêter d'attendre » : le message revient dans la saisie. */
  arreterAttente(): void {
    this.abandonner();
    this.reprendreMessage(this.texteEnvoye);
  }

  private reprendreMessage(text: string): void {
    const msgs = this.messages();
    const dernier = msgs[msgs.length - 1];
    if (dernier?.role === 'user' && dernier.content === text) this.messages.set(msgs.slice(0, -1));
    this.inputText.set(text);
  }

  /** Libellé d'un modèle dans la liste : un modèle sans outils passe par une sortie structurée (moins sûre). */
  modelLabel(m: ModelOption): string {
    return m.tools === false ? `${m.label} — sans outils` : m.label;
  }

  ngAfterViewChecked(): void {
    if (this.shouldScroll) { this.scrollToBottom(); this.shouldScroll = false; }
  }

  private scrollToBottom(): void {
    const el = this.messagesEl?.nativeElement;
    if (el) el.scrollTop = el.scrollHeight;
  }

  /** Une clé du fournisseur choisi est-elle au coffre ? (inconnu ⇒ on laisse le serveur juger) */
  get activeKeyConfigured(): boolean { return this.ai.activeConfigured(); }

  get activeModel(): string { return this.ai.model(); }

  /** Choix rapide, gardé sur le serveur (même préférence que la page « Intelligence artificielle »). */
  chooseProvider(id: string): void { this.savePref(this.ai.setProvider(id as AiProvider)); }
  chooseModel(id: string): void { this.savePref(this.ai.setModel(this.provider(), id)); }

  private savePref(appel: ReturnType<AiSettingsService['setProvider']>): void {
    this.prefSaving.set(true);
    this.prefMessage.set('');
    appel.subscribe({
      next: () => this.prefSaving.set(false),
      error: (err: HttpErrorResponse) => {
        this.prefSaving.set(false);
        this.prefMessage.set(err?.error?.error ?? 'Choix non enregistré : erreur du serveur.');
        this.ai.load(true);
      },
    });
  }

  toggleSettings(): void { this.showSettings.update(v => !v); }

  useStarter(text: string): void { this.inputText.set(text); this.send(); }

  // ── Gestion des choix ──────────────────────────────────────────────────────

  pickSingle(choice: string): void {
    this.inputText.set(choice);
    this.send();
  }

  toggleMulti(choice: string): void {
    this.selectedChoices.update(set => {
      const next = new Set(set);
      if (next.has(choice)) next.delete(choice);
      else next.add(choice);
      return next;
    });
  }

  isSelected(choice: string): boolean {
    return this.selectedChoices().has(choice);
  }

  sendSelection(): void {
    const sel = Array.from(this.selectedChoices());
    if (!sel.length) return;
    this.inputText.set(sel.join(', '));
    this.selectedChoices.set(new Set());
    this.send();
  }

  focusOther(): void {
    this.chatInputEl?.nativeElement.focus();
  }

  // ── Envoi ──────────────────────────────────────────────────────────────────

  /**
   * L'historique tel qu'il repart vers le serveur : du texte seulement (I4). Une
   * proposition y est résumée en une phrase, avec ce que l'utilisateur en a fait :
   * l'agent ne revoit jamais les opérations elles-mêmes.
   */
  private historyForAi(msgs: ChatMessage[]): ChatMessage[] {
    return msgs.map(m => {
      if (m.role !== 'assistant' || !m.proposal) return { role: m.role, content: m.content };
      const etat = ETAT_POUR_IA[m.proposal_state ?? 'proposed'];
      return { role: m.role, content: `${m.content}\n\n[${etat} : ${m.proposal.resume?.texte ?? ''}]` };
    });
  }

  send(): void {
    const text = this.inputText().trim();
    if (!text || this.loading()) return;
    if (!this.activeKeyConfigured) {
      this.error.set(`Aucune clé d'API pour ${this.ai.labelOf(this.provider())} : enregistrez-la sur la page « Intelligence artificielle ».`);
      return;
    }

    this.messages.update(msgs => [...msgs, { role: 'user', content: text }]);
    this.inputText.set('');
    this.selectedChoices.set(new Set());
    this.loading.set(true);
    this.error.set(''); this.aiError.set(null);
    this.shouldScroll = true;
    this.sessionEnvoi = this.state.specSessionId();
    this.texteEnvoye = text;
    this.debutEnvoi = Date.now();
    this.erreurAvant = this.etatModele()?.error ?? null;
    const provider = this.provider();
    const model = this.activeModel;
    if (provider === 'modal') this.relever();

    // Le serveur lit la spec en base (I4 : `app_id`) : ce qui est en attente est enregistré d'abord.
    this.envoi = this.state.ensureSaved().pipe(
      switchMap(id => provider === 'modal'
        ? this.api.chatDiffere(id, this.historyForAi(this.messages()), provider, model)
        : this.api.chat(id, this.historyForAi(this.messages()), provider, model)),
    ).subscribe({
      next: res => {
        const updated: DisplayMessage[] = [...this.messages(), {
          role: 'assistant', content: res.content,
          choices: res.choices ?? null,
          proposal: res.proposal ?? null,
          proposal_state: res.proposal ? 'proposed' : undefined,
          truncated: res.truncated || undefined,
        }];
        if (res.context) { this.mesureSeq++; this.contexte.set(res.context); }
        this.usage.set(res.usage ?? null);
        this.messages.set(updated);
        this._persistChat(updated);
        this.loading.set(false);
        if (res.proposal?.auto) this.apply(updated.length - 1);
        if (provider === 'modal') this.relever();
        this.shouldScroll = true;
      },
      error: (err: HttpErrorResponse) => {
        const corps = err.error;
        // Le serveur d'App Builder lui-même a lâché (redémarrage, coupure) : ce n'est pas le modèle.
        const serveurCoupe = corps?.code === 'tour_perdu'
          || ([0, 502, 503, 504].includes(err.status) && typeof corps?.code !== 'string');
        if (corps?.context) { this.mesureSeq++; this.contexte.set(corps.context); }
        if (corps?.code === 'key_not_configured') this.ai.load(true);
        // IA du lab (moteur `modal`) : tout corps `ai_*` est rendu par <app-ai-error> ; aucun
        // tour n'a abouti, le message revient dans la saisie pour être renvoyé tel quel.
        const iaDuLab = typeof corps?.code === 'string' && corps.code.startsWith('ai_');
        this.aiError.set(iaDuLab ? corps : null);
        if (err.status === 413 || err.status === 400 || iaDuLab || serveurCoupe || this.state.savedId() === null) {
          // Rien n'est parti : le message refusé quitte la liste et son texte revient dans la saisie.
          this.reprendreMessage(text);
        }
        if (err.status === 413) {
          this.error.set(corps?.error ?? 'Cet envoi ne tient pas dans le modèle choisi.');
        } else if (this.state.saveStatus() === 'error') {
          this.error.set("La spécification n'a pas pu être enregistrée : corrigez-la avant d'interroger l'agent.");
        } else if (iaDuLab) {
          this.error.set('');      // <app-ai-error> affiche la phrase et, s'il y en a un, le lien
        } else if (serveurCoupe) {
          this.error.set("Le serveur d'App Builder n'a pas répondu (redémarrage ou coupure) : ce n'est pas le modèle. "
            + 'Votre message est dans la saisie, renvoyez-le.');
        } else {
          this.error.set(`Erreur : ${corps?.error ?? corps?.detail ?? messageHttp(err.status)}`);
        }
        this.loading.set(false);
        if (provider === 'modal') this.relever();
        this.shouldScroll = true;
      },
    });
  }

  // ── Propositions (I4) ──────────────────────────────────────────────────────

  apply(msgIndex: number): void {
    const msg = this.messages()[msgIndex];
    const p = msg?.proposal;
    if (!p || this.patchBusy() || msg.proposal_state !== 'proposed') return;
    if (!p.operations.length) return;   // refus partiel : les opérations valides s'appliquent seules
    if (p.resume?.destructive
        && !confirm('Cette proposition retire, renomme ou raccourcit des éléments de la spécification. '
          + "L'appliquer quand même ? (annulable juste après)")) return;
    this.patchBusy.set(true);
    this.error.set(''); this.aiError.set(null);
    this.state.applyOperations(p.operations, p.base_version).subscribe({
      next: application => {
        this.markProposal(msgIndex, { proposal_state: 'applied', application_id: application.id, proposal_errors: undefined });
        this.patchBusy.set(false);
      },
      error: (err: HttpErrorResponse) => this.applyFailed(msgIndex, err),
    });
  }

  private applyFailed(msgIndex: number, err: HttpErrorResponse): void {
    const corps = err.error ?? {};
    if (err.status === 409 && corps.code === 'version_perimee') {
      // La spec a changé depuis la proposition : on relit la version du serveur, puis
      // l'utilisateur peut redemander une proposition sur cette version.
      this.markProposal(msgIndex, { proposal_state: 'stale' });
      this.state.reloadFromServer().subscribe({
        next: () => this.patchBusy.set(false),
        error: () => { this.patchBusy.set(false); this.error.set('La spécification n\'a pas pu être relue.'); },
      });
      return;
    }
    if (err.status === 400) {
      const erreurs: string[] = Array.isArray(corps.erreurs) && corps.erreurs.length
        ? corps.erreurs.map(String) : [String(corps.error ?? 'Proposition refusée par le serveur.')];
      this.markProposal(msgIndex, { proposal_state: 'refused', proposal_errors: erreurs });
      this.patchBusy.set(false);
      return;
    }
    this.error.set(`${corps.error ?? corps.detail ?? messageHttp(err.status)}`);
    this.patchBusy.set(false);
    this.shouldScroll = true;
  }

  /** Après un 409 : relance l'agent pour qu'il refasse sa proposition sur la version actuelle. */
  askAgain(): void {
    this.inputText.set('La spécification a changé depuis ta dernière proposition : refais-la sur la version actuelle.');
    this.send();
  }

  /** Après un refus du serveur : renvoie les erreurs à l'agent, pour qu'il corrige sa proposition. */
  askFix(msgIndex: number): void {
    const msg = this.messages()[msgIndex];
    const erreurs = msg?.proposal_errors?.length ? msg.proposal_errors : msg?.proposal?.erreurs ?? [];
    this.inputText.set(`Ta proposition a été refusée par le serveur :\n- ${erreurs.join('\n- ')}\nCorrige-la.`);
    this.send();
  }

  undo(msgIndex: number): void {
    const id = this.messages()[msgIndex]?.application_id;
    if (id == null || this.patchBusy()) return;
    if (!confirm('Annuler cette application ? La spécification revient à son état d\'avant ; ce que vous avez modifié depuis est perdu.')) return;
    this.patchBusy.set(true);
    this.error.set(''); this.aiError.set(null);
    this.state.undoAgentPatch(id).subscribe({
      next: () => { this.markProposal(msgIndex, { proposal_state: 'undone' }); this.patchBusy.set(false); },
      error: (err: HttpErrorResponse) => {
        this.error.set(`${err.error?.error ?? messageHttp(err.status)}`);
        this.patchBusy.set(false);
      },
    });
  }

  /** L'état d'une proposition est enregistré avec la conversation : il survit à un rechargement. */
  private markProposal(msgIndex: number, patch: Partial<DisplayMessage>): void {
    const updated = this.messages().map((m, i) => (i === msgIndex ? { ...m, ...patch } : m));
    this.messages.set(updated);
    this._persistChat(updated);
    this.shouldScroll = true;
  }

  /** Seule la dernière application encore en place s'annule : c'est la seule qui porte le bouton. */
  canUndo(msgIndex: number): boolean {
    const msgs = this.messages();
    const m = msgs[msgIndex];
    if (m?.application_id == null || m.proposal_state !== 'applied') return false;
    return !msgs.some((o, i) => i !== msgIndex && o.proposal_state === 'applied' && (o.application_id ?? 0) > m.application_id!);
  }

  /** Message de l'ancien protocole (patch complet) : il ne s'applique plus, il se redemande. */
  isLegacyPatch(msg: DisplayMessage): boolean {
    return msg.role === 'assistant' && !msg.proposal && !!msg.spec_patch;
  }

  onKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      if (!this.depasse()) this.send();
    }
  }

  clearHistory(): void {
    if (!confirm("Effacer tout l'historique de conversation ? Cette action est irréversible.")) return;
    this.messages.set([]);
    this.error.set(''); this.aiError.set(null);
    this.selectedChoices.set(new Set());
    this._persistChat([]);
  }

  private _persistChat(msgs: DisplayMessage[]): void {
    const id = this.state.savedId();
    if (id == null) return;
    this.state.setChatHistory(msgs as PersistedChatMessage[]);
    this.api.saveChatHistory(id, msgs as PersistedChatMessage[]).subscribe();
  }

  formatContent(content: string): string {
    return content
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/\n/g, '<br>');
  }
}
