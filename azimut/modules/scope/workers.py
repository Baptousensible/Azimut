"""Worker d'Azimut Scope : parcours des deux dossiers (lecture seule)."""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from azimut.core.workers import BaseWorker
from azimut.modules.scope import engine as eng

# Quelques lectures simultanées suffisent : le disque reste le facteur limitant.
HASH_WORKERS = 4


class CompareWorker(BaseWorker):
    """Compte les fichiers des deux dossiers ; en audit, calcule les empreintes vérifiables.

    Les vidéos sont exclues de l'audit : aucun octet n'est lu pour elles, elles
    restent comparées par nom et effectif. Résultat : `engine.Comparison`.
    """

    steps_planned = Signal(object)                 # [(clé, libellé, nombre de fichiers), …]

    def __init__(self, folder_a: Path | str, folder_b: Path | str, parent: QObject | None = None,
                 *, file_kind: str = eng.FILE_KIND_DEFAULT,
                 file_kinds: Iterable[str] | None = None,
                 compare_content: bool = False) -> None:
        super().__init__(parent)
        self._a, self._b = folder_a, folder_b
        self._file_kind = file_kind
        self._file_kinds = tuple(file_kinds) if file_kinds is not None else None
        self._compare_content = compare_content
        self.ok_count = 0
        self.error_count = 0
        self.summary = ""

    def do_work(self) -> eng.Comparison:
        self.emit_status(self.tr("Analyse de la mère…"))
        a = eng.scan_structure(self._a, cancel=self.is_cancelled, file_kind=self._file_kind,
                               file_kinds=self._file_kinds)
        self.check_cancelled()
        self.emit_status(self.tr("Analyse de la fille…"))
        b = eng.scan_structure(self._b, cancel=self.is_cancelled, file_kind=self._file_kind,
                               file_kinds=self._file_kinds)
        self.check_cancelled()
        if self._compare_content:
            self._fingerprint(a, b)
        cmp = eng.compare(a, b, compare_content=self._compare_content)
        diffs = len(cmp.differences())
        self.ok_count, self.error_count = len(cmp.rows) - diffs, diffs
        audit = ""
        if self._compare_content:
            content = eng.content_summary(cmp)
            audit = (self.tr(" · contenu non vérifié pour {count}").format(
                count=eng.fr_count(content.unverified_files, "fichier", "fichiers"))
                if content.unverified_files else
                (self.tr(" · contenu vérifié (hors vidéos)") if cmp.has_videos
                 else self.tr(" · contenu vérifié")))
        self.summary = self.tr(
            "mère {a_files} / {a_folders} · fille {b_files} / {b_folders} · {diffs}{audit}"
        ).format(
            a_files=eng.fr_count(a.files, "fichier", "fichiers"),
            a_folders=eng.fr_count(a.folders, "dossier", "dossiers"),
            b_files=eng.fr_count(b.files, "fichier", "fichiers"),
            b_folders=eng.fr_count(b.folders, "dossier", "dossiers"),
            diffs=eng.fr_count(diffs, "dossier différent", "dossiers différents"),
            audit=audit)
        self.emit_log("OK" if cmp.identical else "WARN", self.summary)
        return cmp

    def _fingerprint(self, a: eng.Structure, b: eng.Structure) -> None:
        """Calcule les empreintes exactes, puis visuelles des images, avec progression."""
        self.emit_status(self.tr("Calcul des empreintes (lecture seule)…"))
        a.digests, b.digests = {}, {}
        tasks: list[tuple[eng.Structure, str, str, str]] = []
        image_capacity = 0
        for structure in (a, b):
            for folder, kind, name in eng.iter_files(structure):
                # Les vidéos ne sont pas vérifiées : aucun octet n'est lu. Leurs
                # noms et effectifs restent comparés par la structure.
                if not eng.content_audited(kind):
                    continue
                tasks.append((structure, folder, kind, name))
                if kind == eng.FILE_KIND_IMAGES:
                    image_capacity += 1                 # borne haute des tâches visuelles
        if not tasks:
            return
        # La fonction renvoie le total des unités de travail annoncées, pour que
        # les segments et l'échelle de la barre ne puissent pas diverger.
        progress_total = self._announce_steps(len(tasks), image_capacity)
        results = self.map_parallel(self._hash_task, tasks, workers=HASH_WORKERS,
                                    label=self.tr("Empreintes"),
                                    progress_total=progress_total)
        for (structure, folder, kind, name), digest in zip(tasks, results, strict=False):
            if digest:
                eng.record_digest(structure, folder, kind, name, digest)
            else:
                # Sentinelle unique : un fichier illisible ne peut jamais être déclaré
                # identique à un autre fichier. Le WARN a déjà été émis.
                eng.record_digest(structure, folder, kind, name,
                                  f"\x00{structure.root}\x00{folder}\x00{kind}\x00{name}")
        # Jalon forcé : même si les empreintes de deux petits dossiers finissent
        # dans la même fenêtre de limitation, la barre atteint la frontière des
        # deux phases avant que l'analyse visuelle (plus lente) ne commence.
        self.emit_progress(len(tasks), progress_total, self.tr("Empreintes"), force=True)
        self._fingerprint_visuals(a, b, progress_base=len(tasks))
        self.check_cancelled()

    def _announce_steps(self, hashed: int, images: int) -> int:
        """Annonce les phases et renvoie leur total en unités de travail.

        Les images sont déjà comprises dans les fichiers empreintés : elles
        comptent une seconde fois comme travail visuel.
        """
        steps: list[tuple[str, str, int]] = []
        if hashed:
            steps.append(("hash", self.tr("Empreintes (fichiers, rapide)"), hashed))
        if images:
            steps.append(("visual", self.tr("Analyse visuelle (images, plus lente)"), images))
        self.steps_planned.emit(steps)
        return hashed + images

    def _fingerprint_visuals(self, a: eng.Structure, b: eng.Structure, *,
                             progress_base: int) -> None:
        """Calcule les empreintes visuelles des images sans équivalent exact en face.

        Une bibliothèque où les deux côtés sont identiques ne décode donc aucune
        image : l'empreinte perceptuelle ne sert qu'aux fichiers dont les octets
        ont changé. La progression reprend après les empreintes exactes, sur une
        échelle recalculée à partir des seules images réellement à analyser.
        """
        candidates: list[tuple[eng.Structure, str, str, str]] = []
        digest_sets: dict[tuple[int, str, str], set[str]] = {}
        for structure, other in ((a, b), (b, a)):
            for folder, kind, name in eng.iter_files(structure):
                if kind != eng.FILE_KIND_IMAGES:
                    continue
                digest = (structure.digests or {}).get(folder, {}).get(kind, {}).get(name)
                if not digest or digest.startswith("\x00"):
                    continue
                key = (id(other), folder, kind)
                other_digests = digest_sets.get(key)
                if other_digests is None:
                    other_digests = set((other.digests or {}).get(folder, {}).get(kind, {}).values())
                    digest_sets[key] = other_digests
                if digest in other_digests:
                    continue
                candidates.append((structure, folder, kind, name))
        visual_total = self._announce_steps(progress_base, len(candidates))
        if not candidates:
            # Aucune image à décoder : la barre rejoint tout de suite la fin de
            # l'échelle recalculée, sans laisser une phase visuelle fantôme.
            self.emit_progress(progress_base, visual_total,
                               self.tr("Analyse visuelle"), force=True)
            self.emit_log("INFO", self.tr(
                "Empreintes BLAKE2b : {count} · images à comparer visuellement : 0.")
                          .format(count=eng.fr_count(progress_base, "fichier empreinté", "fichiers empreintés")))
            return
        # Rebase explicite : la capacité visuelle initiale est remplacée par les
        # seules images réellement à analyser, et le total diminue d'autant. Le
        # pourcentage ne peut donc qu'avancer, jamais revenir en arrière.
        self.emit_progress(progress_base, visual_total,
                           self.tr("Analyse visuelle"), force=True)
        self.emit_status(self.tr("Analyse visuelle des images…"))
        results = self.map_parallel(self._visual_task, candidates, workers=HASH_WORKERS,
                                    label=self.tr("Analyse visuelle"),
                                    progress_base=progress_base, progress_total=visual_total)
        image_count = 0
        for (structure, folder, kind, name), signature in zip(candidates, results, strict=False):
            if signature is None:
                continue
            eng.record_visual(structure, folder, kind, name, signature)
            image_count += 1
        self._finish_visual_progress(progress_base + len(candidates), visual_total)
        self.emit_log("INFO", self.tr(
            "Empreintes BLAKE2b : {count} · images analysées : {images}."
        ).format(count=eng.fr_count(progress_base, "fichier empreinté", "fichiers empreintés"),
                 images=eng.fr_count(image_count, "image", "images")))

    def _finish_visual_progress(self, completed: int, total: int) -> None:
        """Complète l'échelle si des images n'ont pas eu d'empreinte à calculer."""
        if total > completed:
            self.emit_progress(total, total, self.tr("Analyse visuelle"), force=True)

    def _hash_task(self, task: tuple[eng.Structure, str, str, str]) -> str:
        structure, folder, kind, name = task
        path = eng.file_path(structure, folder, name)
        try:
            digest = eng.full_digest(path, self.is_cancelled)
        except OSError as exc:
            self.emit_log("WARN", self.tr(
                "Fichier illisible, contenu non vérifié : {path} ({error})"
            ).format(path=path, error=exc))
            return ""
        if digest is None:
            self.check_cancelled()
        return digest or ""

    def _visual_task(self, task: tuple[eng.Structure, str, str, str]) -> object | None:
        structure, folder, _kind, name = task
        try:
            return eng.image_signature(eng.file_path(structure, folder, name))
        except OSError:
            # L'empreinte exacte reste valable ; l'image sera simplement
            # comparée comme les autres fichiers si elle est réencodée.
            return None
