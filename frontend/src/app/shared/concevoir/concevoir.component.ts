import { Component, computed, inject, input } from '@angular/core';
import { RouterLink } from '@angular/router';
import { ConceptionService } from '../../core/conception.service';

/**
 * Lot 15 — bouton « Concevoir avec Claude Code » et son état (I5).
 * `part` : `button` (le bouton seul, pour une barre d'outils), `status` (l'état seul),
 * `both` (les deux, l'un sous l'autre). L'état est commun (`ConceptionService`).
 */
@Component({
  selector: 'app-concevoir',
  standalone: true,
  imports: [RouterLink],
  templateUrl: './concevoir.component.html',
  styleUrl: './concevoir.component.scss',
})
export class ConcevoirComponent {
  conc = inject(ConceptionService);

  specId = input<number | null>(null);
  part = input<'button' | 'status' | 'both'>('both');
  /** Classe du bouton : celle de la barre d'outils de l'accueil, ou celle des pages d'édition. */
  buttonClass = input<string>('ed-btn ed-primary');

  /** L'état ne s'affiche que pour la spec qui l'a produit. */
  readonly shown = computed(() => {
    const s = this.conc.state();
    return s.phase !== 'idle' && (s.specId === null || s.specId === this.specId());
  });

  readonly isError = computed(() => ['timeout', 'failed'].includes(this.conc.state().phase));

  click(): void {
    this.conc.start(this.specId());
  }
}
