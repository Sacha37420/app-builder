/**
 *   npx esbuild src/app/shared/etat-modele/etat-modele.spec.ts --bundle --platform=node --format=esm \
 *     --outfile=/tmp/etat.spec.mjs && node --test /tmp/etat.spec.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DELAI_LANCEMENT_MS as D, EtatModele, afficher, demarre, duree, enPanne, plantePendant } from './etat-modele';

const NOW = '2026-12-30T16:50:00+00:00';
const etat = (e: Partial<EtatModele>): EtatModele =>
  ({ state: null, phase: null, since: null, error: null, error_code: null, checked_at: null, refreshing: false, now: NOW, ...e });

test('durée : heure du serveur, jamais négative ni NaN', () => {
  assert.equal(duree('2026-12-30T16:49:15+00:00', NOW), '45 s');
  assert.equal(duree('2026-12-30T16:47:55+00:00', NOW), '2 min 05 s');
  for (const d of [null, 'Pending', '2026-12-30T17:00:00+00:00']) assert.equal(duree(d, NOW), '');
});

test('démarrage : phase et durée', () => {
  const a = afficher(etat({ state: 'starting', phase: 'load', since: '2026-12-30T16:48:00+00:00' }))!;
  assert.equal(a.ton, 'attente');
  assert.match(a.detail, /chargement du modèle sur le GPU, depuis 2 min 00 s/);
});

test('chaque état connu a une phrase ; le bandeau garde les siens', () => {
  for (const state of ['stopped', 'pending', 'starting', 'ready', 'running', 'crashed', 'unknown'])
    assert.ok(afficher(etat({ state }))!.titre, state);
  assert.equal(afficher(null), null);
  assert.equal(afficher(etat({ error_code: 'not_ready' })), null);
  assert.match(afficher(etat({ error_code: 'credential_refused' }))!.detail, /jeton/);
});

test('plantage : cause dite, y compris pendant une relance par Modal', () => {
  assert.match(afficher(etat({ state: 'crashed', error: 'gpu_memory' }))!.detail, /mémoire du GPU/);
  const relance = etat({ state: 'starting', phase: 'boot', error: 'engine_failed' });
  assert.equal(afficher(relance)!.ton, 'echec');
  assert.ok(enPanne(relance));
});

test('plantage pendant l’envoi, sans confondre avec celui d’avant', () => {
  const plante = etat({ state: 'crashed', error: 'gpu_memory' });
  const relance = etat({ state: 'starting', error: 'gpu_memory' });
  assert.ok(plantePendant(plante, null, D));
  assert.ok(plantePendant(plante, 'gpu_memory', D));        // planté à nouveau
  assert.ok(!plantePendant(plante, null, D - 1));           // relevé d'avant le lancement
  assert.ok(plantePendant(relance, null, D));
  assert.ok(!plantePendant(relance, 'gpu_memory', D));      // échec déjà connu : on laisse sa chance
  for (const e of [null, etat({ state: 'starting' }), etat({ state: 'ready' })]) assert.ok(!plantePendant(e, null, D));
});

test('attente : dite tant que le modèle n’est pas prêt', () => {
  for (const s of ['stopped', 'pending', 'starting']) assert.ok(demarre(etat({ state: s })), s);
  for (const s of ['ready', 'running', 'unknown', null]) assert.ok(!demarre(etat({ state: s })), String(s));
});
