# Plan de l'audit d'Azimut 0.2.0 (avancement)

> **Archive de l'audit 0.2.0** : état courant 0.4.1 dans `CONSTATS.md` (mise à jour du 18 décembre 2026).

Légende : [x] fait et prouvé · [~] partiel · [ ] à faire. Ordre : P0 sécurité/perte de données → P0/P1 plantages et logique →
P1 affichage/ergonomie → P2 polyvalence/compatibilité → P3 docs/hygiène.

## Phase 0 — Mise en place
- [x] Dépôt Git, commit de base `0d07aa4` ; branche `feature/audit-0.2.0`, poursuivie en `feature/audit-0.2.0-suite`.
- [x] Environnement : exécuteur de remplacement au départ (`docs/AUDIT/outils/`), puis pytest + PySide6 + ffmpeg +
  ExifTool réels ; suite complète `596 passed, 2 skipped` en `-q` comme en `-W error` (`CONSTATS.md` § H).
- [x] `docs/AUDIT/00-baseline.md`, `CONSTATS.md`, `DECISIONS.md`, `PLAN.md`.

## Lot 0 — Hygiène (commit isolé)
- [x] H-03 (`.whl`) ; [x] H-01/H-02 (fichiers non suivis supprimés de l'arbre).

## Lot 1 — P0 perte de données / sécurité
- [x] LOG-001 (dedup : exemplaire gardé réécrit) · [x] SEC-001 (argfile ExifTool).
- [x] Relire : `dedup/engine.py` (hachage, seuils, Live Photos), `rename/engine.py` (collisions, annulation — `execute_renames` relu sans défaut trouvé), `takeout/engine.py` (appariement, aucune altération de l'original selon le mode), `core/workers.py` (annulation, processus orphelins), `core/binaries.py`.
  **Fait** par les lots 1, 1a, 1b et 1c (`CONSTATS.md` § D–F) : LOG-005…007, TAKEOUT-001…005, DEDUP-001…005,
  CORE-1…6, chacun avec test rouge puis vert ; `rename/engine.py` relu sans défaut. Cas limites écrits avant lecture
  des tests (`lot1a_cas_limites.md`, `lot1b_cas_limites.md`, `lot1c_cas_limites.md`).

## Lot 2 — P1
- [x] PKG-001 (empreintes épinglées, échec par défaut) : `packaging/binaries.lock.json`, codes d'échec 2/3/4, `--allow-unpinned` explicite, tests à réseau simulé.
- [x] I18N-001 (chaînes des modules) : 27 catalogues complets (1 446 messages chacun au 18 décembre 2026, 0 `unfinished`), tests AST `tests/ui/test_i18n_literals.py` et `test_translatable_strings.py`, contrôle release `--missing --fallback`.

## Lot 3 — P2
- [x] LOG-002 (repli libaom pour AV1 < 64 px, `ea3fc33`) · [x] LOG-013 (encodage d'image figé arrêté à 180 s, un
  seul réessai avec le preset suivant, `1e8a427`) · [x] SEC-002 (PlainText sur les labels de données externes) · [ ] I18N-003 (RTL, `qtbase_*` zh/nb) · [x] AZ-C03/C14 (`fit_to_screen` / `fit_to_content`, `tests/core/test_screenfit.py`) · [x] AZ-C04 (tags ARM64 + repli PATH, voir `COMPATIBILITE.md`) · [ ] AZ-C07/C11/C12/C13 · [x] AZ-C10 (`name_key()` NFC dans `DirIndex`, `tests/takeout/test_unicode_names.py`) · [x] H-04 (licence GPL-3.0-or-later, `LICENSE`, `THIRD_PARTY_NOTICES.md`, paquets).
- [x] Configuration ruff raisonnable + tri des constats (LINT-001) ; [ ] bandit ; vulture (non exécutés dans la CI) ; [~] `pip-audit` (exécuté en CI sur `requirements-build.txt` seulement, pas sur les dépendances d'exécution).

## Lot 4 — P3
- [x] D-01…D-06 · [x] LOG-003 · [x] LOG-004 (exports en 0644, préfs/journaux en 0600) · [x] LOG-010 (état « JSON illisible ») · [x] PKG-002 · [x] CI-001 (Python 3.11).

## Phase 4 — Vérification globale (§ 8)
Voir `RAPPORT_FINAL.md` : la matrice est remplie avec le statut réel de chaque ligne. `pytest -q` et `-W error` sont
faits (`596 passed, 2 skipped`, § H de `CONSTATS.md`) ; ordre aléatoire, plateformes, xvfb et installeurs restent à
exécuter.
