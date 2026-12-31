"""Aperçus média d'Azimut : chargement image/vidéo/audio/PDF/texte et widgets de prévisualisation."""
from __future__ import annotations

import os  # noqa: F401 - les tests peuvent remplacer media_preview.os
import subprocess
import sys
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Callable
from PySide6.QtCore import QCoreApplication, QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImage, QImageReader, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QSlider, QStackedWidget, QVBoxLayout, QWidget
from azimut.core import binaries, native, proctree
from azimut.core.ffmpeg_args import SAFE_INPUT_FLAGS, drop_neutral_input, input_spec, neutral_input
from azimut.core.image_limits import pixels_exceed
from azimut.core.logs import get_logger
from azimut.core.paths import user_cache_dir
from azimut.core.system_tools import find_system_tool
from azimut.ui import icons
from azimut.ui.controls import MirroredSlider, NoWheelSlider
from azimut.ui.fonts import fixed_font, ui_font
from azimut.ui.theme import busy_cursor, caption_point_size, connect_theme, scaled, token
try:                                                  # PySide6-Addons : lecture vidéo intégrée
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
    MULTIMEDIA_AVAILABLE = True
except Exception:                                     # PySide6-Essentials seul : pas de lecteur
    MULTIMEDIA_AVAILABLE = False


log = get_logger(__name__)


def _unavailable() -> str:
    """Texte de repli de l'aperçu."""
    return QCoreApplication.translate("Widgets", "Aperçu indisponible")


def plain_message(parent: QWidget | None, icon: QMessageBox.Icon, title: str, text: str,
                  buttons: QMessageBox.StandardButton = QMessageBox.StandardButton.Ok,
                  default: QMessageBox.StandardButton | None = None) -> int:
    """QMessageBox dont le texte reste littéral (nom de fichier, chemin, tag externe)."""
    box = QMessageBox(parent)
    box.setIcon(icon)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setStandardButtons(buttons)
    if default is not None:
        box.setDefaultButton(default)
    return box.exec()



# ─────────────────────────────────────────────────────────────────────────────
# Aperçu d'image / de vidéo
# ─────────────────────────────────────────────────────────────────────────────
VIDEO_EXT = frozenset({".mp4", ".mkv", ".mov", ".avi", ".flv", ".wmv", ".m4v", ".mxf", ".ts", ".mts",
                       ".m2ts", ".vob", ".mpg", ".mpeg", ".m2v", ".3gp", ".3g2", ".f4v", ".asf",
                       ".ogv", ".webm", ".dv", ".qt"})
AUDIO_EXT = frozenset({".mp3", ".m4a", ".m4b", ".aac", ".wav", ".flac", ".ogg", ".oga", ".opus",
                       ".wma", ".mka", ".aiff", ".aif", ".aifc", ".amr", ".ac3", ".mp2", ".wv",
                       ".caf", ".au", ".spx"})
TEXT_EXT = frozenset({".json", ".geojson", ".txt", ".md", ".csv", ".tsv", ".xml", ".html", ".htm", ".yml",
                      ".yaml", ".ini", ".log", ".srt", ".vtt", ".nfo", ".xmp"})
# Types qu'on accepte de lancer ; tout le reste (exécutable, script, type inconnu) n'est jamais lancé.
OPENABLE_EXTS = VIDEO_EXT | AUDIO_EXT | TEXT_EXT | {
    ".pdf", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".avif", ".raw", ".cr2", ".nef", ".arw", ".dng",
}
TEXT_PREVIEW_MARK = "\x00text\x00"          # préfixe : l'aperçu est du texte brut (police fixe, aligné à gauche)
TEXT_PREVIEW_BYTES = 16384
TEXT_PREVIEW_LINES = 24
_PLUGINS_DONE = False
_POOL: QThreadPool | None = None


def _pool() -> QThreadPool:
    """Pool de threads partagé par tous les aperçus (2 chargements simultanés au plus)."""
    global _POOL
    if _POOL is None:
        _POOL = QThreadPool()
        _POOL.setMaxThreadCount(2)
    return _POOL


def _register_pillow_plugins() -> None:
    """Active HEIC/HEIF si pillow-heif est installé (une seule fois)."""
    global _PLUGINS_DONE
    if _PLUGINS_DONE:
        return
    _PLUGINS_DONE = True
    try:
        from pillow_heif import register_heif_opener
        register_heif_opener()
    except Exception:                                  # module absent ou inutilisable : on s'en passe
        log.debug("pillow-heif indisponible : HEIC/HEIF seulement si Pillow les gère nativement")
    try:
        import pillow_jxl  # noqa: F401  (greffon facultatif : JPEG XL)
    except Exception:
        log.debug("pillow-jxl indisponible : JPEG XL décodé par ffmpeg à défaut")


def _too_many_pixels(path: Path) -> bool:
    """Dimensions de l'en-tête au-delà de la borne commune, sans décoder l'image (REV-R3)."""
    try:
        from PIL import Image
    except Exception as exc:
        Image = None                                  # Pillow absent : Qt et la sonde native décideront
        log.debug("Pillow indisponible pour l'en-tête de %s : %s", path, exc)
    if Image is not None:
        try:
            _register_pillow_plugins()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(path) as im:
                    if pixels_exceed(*im.size):
                        return True
        except Image.DecompressionBombError as exc:
            # Au-delà de 2 × MAX_IMAGE_PIXELS, Pillow refuse d'ouvrir : c'est un refus, pas une erreur.
            log.debug("En-tête Pillow au-delà de la limite (%s) : %s", path, exc)
            return True
        except Exception as exc:                     # format non Pillow ou en-tête illisible
            log.debug("En-tête Pillow illisible pour %s : %s", path, exc)
    try:
        probe = native.image_probe(path)
        if probe is not None and pixels_exceed(probe[0], probe[1]):
            return True
    except Exception as exc:
        log.debug("Sonde native d'en-tête impossible pour %s : %s", path, exc)
    try:
        reader = QImageReader(str(path))
        header = reader.size()
        if header.isValid() and pixels_exceed(header.width(), header.height()):
            return True
    except Exception as exc:
        log.debug("En-tête Qt illisible pour %s : %s", path, exc)
    return False


def _load_image_file(path: Path, size: int) -> QImage | None:
    """Image → miniature QImage via Pillow (orientation EXIF respectée) ; None si illisible."""
    try:
        from PIL import Image, ImageOps
        _register_pillow_plugins()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            im = Image.open(path)
        with im as im:
            # Contrôle de l'en-tête AVANT tout décodage (draft/transpose/thumbnail) :
            # une image piégée ne doit pas faire allouer une matrice démesurée (REV-R3).
            if pixels_exceed(*im.size):
                log.debug("Aperçu image refusé (trop de pixels : %s) : %s", im.size, path)
                return None
            try:
                im.draft("RGB", (size * 2, size * 2))   # JPEG : décodage réduit
            except Exception as exc:                     # toute erreur Pillow : décodage complet
                log.debug("draft() ignoré pour cet aperçu : %s", exc)
            im.thumbnail((size, size))
            im = ImageOps.exif_transpose(im)
            rgba = im.convert("RGBA")
        w, h = rgba.size
        data = rgba.tobytes("raw", "RGBA")
        return QImage(data, w, h, w * 4, QImage.Format.Format_RGBA8888).copy()
    except Exception as exc:
        log.debug("Aperçu image impossible (%s) : %s", path, exc)
        return None


_PREVIEW_POLL = 0.1                                  # granularité d'annulation
_PREVIEW_KILL_GRACE = 1.0                            # délai après SIGTERM avant SIGKILL
_PREVIEW_TASKKILL_TIMEOUT = 5.0                      # délai laissé à taskkill sous Windows
_RELEASE_TIMEOUT = 2.0                               # attente bornée de libération du fichier
_FRAME_MIN_INTERVAL = 1 / 30                        # ~30 images/s pendant la lecture
_FRAME_SLACK = 0.008                                 # tolérance de gigue : 30 i/s restent fluides


def _kill_preview_tree(proc: subprocess.Popen) -> None:
    """Arrête l'outil d'aperçu et son sous-arbre : un wrapper a pu lancer le vrai binaire."""
    proctree.kill_process_tree(proc, is_windows=sys.platform == "win32",
                               grace=_PREVIEW_KILL_GRACE, taskkill_timeout=_PREVIEW_TASKKILL_TIMEOUT)


def _run_preview(cmd: list[str], *, timeout: float = 20.0,
                 is_current: Callable[[], bool] = lambda: True) -> bool:
    """Lance un outil d'aperçu sans capturer sa sortie et l'arrête dès que l'aperçu n'est plus courant.

    Les images sont écrites dans un fichier temporaire : stdout/stderr ne servent à rien et sont jetés, ce
    qui borne la mémoire (SUBPROC-003). True si l'outil a pu être lancé.
    """
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **kwargs)
    except OSError as exc:
        log.debug("Aperçu : lancement impossible (%s)", exc)
        return False
    proctree.remember_group(proc)
    deadline = time.monotonic() + timeout
    try:
        while proc.poll() is None:
            if not is_current():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_PREVIEW_POLL, remaining))
    finally:
        if proc.poll() is None:
            _kill_preview_tree(proc)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                log.debug("Aperçu : l'outil s'arrête lentement après arrêt forcé")
    return True


def _load_ffmpeg_still(path: Path, size: int, label: str,
                       is_current: Callable[[], bool] = lambda: True) -> tuple[QImage | None, str]:
    """Décode une image avec ffmpeg quand Pillow/Qt n'ont pas le décodeur (AVIF, JPEG XL, RAW exotiques…)."""
    info = binaries.resolve("ffmpeg")
    if not info.available:
        return None, QCoreApplication.translate("Widgets", "{label}\n{name}\n(ffmpeg requis pour l'aperçu)").format(label=label, name=path.name)
    tmp = user_cache_dir() / f"preview_{uuid.uuid4().hex}.png"
    image = QImage()
    scratch: Path | None = None
    try:
        try:
            source, scratch = neutral_input(path, cancel=lambda: not is_current())   # « % » : motif de séquence
        except OSError as exc:
            log.debug("Aperçu : lecture impossible (%s) : %s", path, exc)
            return None, f"{_unavailable()}\n{path.name}"
        cmd = [str(info.path), "-y", "-loglevel", "error", *SAFE_INPUT_FLAGS, "-i", input_spec(source),
               "-frames:v", "1", "-vf",
               f"scale={size}:{size}:force_original_aspect_ratio=decrease", str(tmp)]
        _run_preview(cmd, is_current=is_current)
        if tmp.exists() and tmp.stat().st_size > 0:
            image = QImage(str(tmp))
    finally:
        drop_neutral_input(scratch)
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            log.debug("Fichier temporaire non supprimé (%s) : %s", tmp, exc)
    if image.isNull():
        return None, f"{_unavailable()}\n{path.name}"
    return image, ""


def _load_avif_frame(path: Path, size: int) -> tuple[QImage | None, str]:
    """Conservé pour compatibilité : AVIF via ffmpeg."""
    return _load_ffmpeg_still(path, size, "AVIF")


def _load_qt_image(path: Path, size: int) -> QImage | None:
    """Dernier recours : les lecteurs d'image de Qt (selon les plugins installés)."""
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    header = reader.size()
    if header.isValid() and pixels_exceed(header.width(), header.height()):
        log.debug("Aperçu Qt refusé (trop de pixels : %s×%s) : %s", header.width(), header.height(), path)
        return None
    image = reader.read()
    if image.isNull():
        return None
    return image.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)


def _render_pdf_qtpdf(path: Path, size: int) -> QImage | None:
    """Première page via QtPdf, quand la roue PySide6 complète est installée."""
    try:
        from PySide6.QtCore import QSize
        from PySide6.QtPdf import QPdfDocument
    except Exception:                                  # PySide6-Essentials : pas de QtPdf
        return None
    doc = QPdfDocument()
    try:
        if doc.load(str(path)) != QPdfDocument.Error.None_ or doc.pageCount() < 1:
            return None
        page = doc.pagePointSize(0)
        ratio = min(size / max(page.width(), 1.0), size / max(page.height(), 1.0))
        target = QSize(max(1, round(page.width() * ratio)), max(1, round(page.height() * ratio)))
        image = doc.render(0, target)
        return None if image.isNull() else image
    except Exception as exc:
        log.debug("Aperçu PDF (QtPdf) impossible (%s) : %s", path, exc)
        return None
    finally:
        doc.close()


def _has_pdf_header(path: Path) -> bool:
    """Vrai si le fichier commence réellement par l'en-tête PDF ``%PDF-``."""
    try:
        with open(path, "rb") as handle:
            return handle.read(5) == b"%PDF-"
    except OSError:
        return False


def _render_pdf_external(path: Path, size: int,
                         is_current: Callable[[], bool] = lambda: True) -> QImage | None:
    """Première page via un outil système : QtPdf n'est pas livré avec PySide6-Essentials.

    Poppler puis Ghostscript, dans cet ordre ; le premier outil disponible qui produit une
    image gagne. Aucun n'est requis pour le reste de l'application. Un faux PDF (SVG/MVG
    renommé) ne doit jamais atteindre ces outils, et tous rendent une image bornée à ``size``.
    """
    if not _has_pdf_header(path):
        log.debug("Aperçu PDF refusé (en-tête absent) : %s", path)
        return None
    tmp_png = user_cache_dir() / f"preview_{uuid.uuid4().hex}.png"
    prefix = tmp_png.with_suffix("")
    gs_args = ["-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=png16m", "-dFirstPage=1",
               "-dLastPage=1", "-r96", f"-g{size}x{size}", "-dFIXEDMEDIA", "-dPDFFitPage",
               f"-sOutputFile={tmp_png}", str(path)]
    commands: list[tuple[str, list[str]]] = [
        ("pdftoppm", ["-f", "1", "-l", "1", "-scale-to", str(size), "-png", "-singlefile",
                      str(path), str(prefix)]),
        ("pdftocairo", ["-f", "1", "-l", "1", "-scale-to", str(size), "-png", "-singlefile",
                        str(path), str(prefix)]),
    ]
    if sys.platform == "win32":
        commands.append(("gswin64c", gs_args))
    else:
        # ImageMagick peut déléguer un PDF à un Ghostscript sans borne de dimensions :
        # on ne l'emploie pas du tout pour les PDF, gs étant borné ci-dessus.
        commands.append(("gs", gs_args))
    try:
        for name, args in commands:
            if not is_current():
                return None
            exe = find_system_tool(name, allow_local=True)
            if exe is None:
                continue
            if not _run_preview([exe, *args], is_current=is_current):
                continue
            if tmp_png.exists() and tmp_png.stat().st_size > 0:
                image = QImage(str(tmp_png))
                if not image.isNull():
                    return image.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                                        Qt.TransformationMode.SmoothTransformation)
    finally:
        for leftover in (tmp_png, prefix.with_suffix(".png")):
            try:
                leftover.unlink(missing_ok=True)
            except OSError as exc:
                log.debug("Image temporaire non supprimée (%s) : %s", leftover, exc)
    return None


def _pdf_unavailable_text(path: Path) -> str:
    return QCoreApplication.translate(
        "Widgets", "PDF\n{name}\n(aperçu indisponible : installez poppler ou Ghostscript)").format(
            name=path.name)


def _load_pdf_page(path: Path, size: int,
                   is_current: Callable[[], bool] = lambda: True) -> tuple[QImage | None, str]:
    """Première page d'un PDF : QtPdf si présent, sinon un moteur système."""
    if not _has_pdf_header(path):
        log.debug("Aperçu PDF refusé (en-tête absent) : %s", path)
        return None, _pdf_unavailable_text(path)
    image = _render_pdf_qtpdf(path, size)
    if image is None or image.isNull():
        image = _render_pdf_external(path, size, is_current)
    if image is None or image.isNull():
        return None, _pdf_unavailable_text(path)
    flat = QImage(image.size(), QImage.Format.Format_ARGB32)
    flat.fill(Qt.GlobalColor.white)                      # les PDF sont transparents : fond blanc
    painter = QPainter(flat)
    painter.drawImage(0, 0, image)
    painter.end()
    return flat, ""


def _load_audio_cover(path: Path, size: int,
                      is_current: Callable[[], bool] = lambda: True) -> tuple[QImage | None, str]:
    """Pochette intégrée d'un fichier audio (ffmpeg) ; sans pochette, repli sur le nom."""
    if binaries.resolve("ffmpeg").available:
        image, _ = _load_ffmpeg_still(path, size, "Audio", is_current)
        if image is not None and not image.isNull():
            return image, ""
    return None, QCoreApplication.translate("Widgets", "Audio\n{name}").format(name=path.name)


def _load_text_snippet(path: Path) -> tuple[QImage | None, str]:
    """Début d'un fichier texte (JSON mis en forme) ; le préfixe demande un affichage monospace aligné à gauche."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(TEXT_PREVIEW_BYTES + 1)
    except OSError:
        return None, f"{_unavailable()}\n{path.name}"
    truncated = len(raw) > TEXT_PREVIEW_BYTES
    text = raw[:TEXT_PREVIEW_BYTES].decode("utf-8", errors="replace")
    if path.suffix.lower() in (".json", ".geojson") and not truncated:
        try:
            import json
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except (ValueError, RecursionError) as exc:   # JSON invalide : on montre le texte tel quel
            log.debug("JSON d'aperçu invalide, texte brut conservé : %s", exc)
    lines = text.splitlines()
    shown = lines[:TEXT_PREVIEW_LINES]
    shown = [ln if len(ln) <= 90 else ln[:89] + "…" for ln in shown]
    if truncated or len(lines) > len(shown):
        shown.append("…")
    return None, TEXT_PREVIEW_MARK + "\n".join(shown)


def _load_video_frame(path: Path, size: int, is_current: Callable[[], bool]) -> tuple[QImage | None, str]:
    """Une image extraite avec ffmpeg (exception assumée à la règle « pas de subprocess direct »)."""
    info = binaries.resolve("ffmpeg")
    if not info.available:
        return None, QCoreApplication.translate("Widgets", "Vidéo\n{name}\n(ffmpeg requis pour l'aperçu)").format(name=path.name)
    tmp = user_cache_dir() / f"preview_{uuid.uuid4().hex}.png"
    try:
        for seek in (["-ss", "1"], []):               # 1 s ; sinon première image (vidéo très courte)
            if not is_current():
                return None, ""
            cmd = [str(info.path), "-y", "-loglevel", "error", *SAFE_INPUT_FLAGS, *seek,
                   "-i", input_spec(path), "-frames:v", "1", "-vf",
                   f"scale={size}:{size}:force_original_aspect_ratio=decrease", str(tmp)]
            if not _run_preview(cmd, is_current=is_current):
                break
            if not is_current():
                return None, ""
            if tmp.exists() and tmp.stat().st_size > 0:
                break
        image = QImage(str(tmp)) if tmp.exists() else QImage()
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            log.debug("Fichier temporaire non supprimé (%s) : %s", tmp, exc)
    if image.isNull():
        return None, QCoreApplication.translate("Widgets", "Vidéo\n{name}\n({reason})").format(name=path.name, reason=_unavailable().lower())
    return image, ""


def load_preview(path: Path, size: int,
                 is_current: Callable[[], bool] = lambda: True) -> tuple[QImage | None, str]:
    """Charge l'aperçu d'un fichier : (image, texte de repli). Sans Qt GUI : utilisable hors du thread principal."""
    path = Path(path)
    ext = path.suffix.lower()
    if not path.is_file():
        return None, _unavailable()
    if ext in VIDEO_EXT:
        return _load_video_frame(path, size, is_current)
    if ext in AUDIO_EXT:
        return _load_audio_cover(path, size, is_current)
    if ext == ".pdf":
        return _load_pdf_page(path, size, is_current)
    if ext in TEXT_EXT:
        return _load_text_snippet(path)
    if _too_many_pixels(path):
        log.debug("Aperçu refusé (image trop grande) : %s", path)
        return None, f"{_unavailable()}\n{path.name}"
    image = _load_image_file(path, size)
    if image is None or image.isNull():
        image = _load_qt_image(path, size)
    if image is None or image.isNull():
        if not is_current():
            return None, ""
        # Pillow et Qt n'ont pas su : ffmpeg décode la plupart des formats (AVIF, JPEG XL, TIFF exotiques…)
        return _load_ffmpeg_still(
            path, size, ext.lstrip(".").upper() or QCoreApplication.translate("Widgets", "Image"), is_current)
    return image, ""


class _PreviewSignals(QObject):
    done = Signal(int, object, str)                   # (jeton, QImage | None, texte)


def _start_tracked_task(tasks: list["_PreviewTask"], task: "_PreviewTask") -> None:
    tasks[:] = [item for item in tasks if not item.finished.is_set()]
    tasks.append(task)


def _wait_tracked_tasks(tasks: list["_PreviewTask"], timeout: float) -> None:
    deadline = time.monotonic() + max(0.0, timeout)
    for task in [item for item in tasks if item.started.is_set()]:
        task.finished.wait(max(0.0, deadline - time.monotonic()))
    tasks[:] = [item for item in tasks if not item.finished.is_set()]


class _PreviewTask(QRunnable):
    def __init__(self, token_: int, path: Path, size: int, signals: _PreviewSignals,
                 is_current: Callable[[], bool],
                 finished: threading.Event | None = None) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._token, self._path, self._size = token_, path, size
        self._signals, self._is_current = signals, is_current
        self.started = threading.Event()
        self.finished = finished if finished is not None else threading.Event()

    def run(self) -> None:
        self.started.set()
        try:
            if not self._is_current():
                return
            try:
                image, text = load_preview(self._path, self._size, self._is_current)
            except Exception:                          # une tâche ne doit jamais rester muette
                log.exception("Chargement d'aperçu impossible : %s", self._path)
                image, text = None, _unavailable()
            if not self._is_current():
                return
            try:
                self._signals.done.emit(self._token, image, text)
            except RuntimeError as exc:                # widget détruit entre-temps
                log.debug("Émission d'aperçu ignorée : %s", exc)
        except Exception:                              # dernier rempart : always emit/hide failure
            log.exception("Aperçu impossible : %s", self._path)
            try:
                self._signals.done.emit(self._token, None, _unavailable())
            except Exception as exc:                   # widget détruit entre-temps
                log.debug("Émission d'aperçu ignorée : %s", exc)
        finally:
            self.finished.set()


def _clock(ms: int) -> str:
    """Durée en mm:ss (heures au-delà de 60 minutes)."""
    seconds = max(0, int(ms)) // 1000
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


class SeekSlider(MirroredSlider):
    """Curseur de position : un clic n'importe où sur la piste place la lecture à cet endroit.

    QSlider ne réagit par défaut qu'aux flèches et aux pages ; ici, la position du clic est
    convertie en temps, puis le glissement continue normalement.
    """

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            self.setSliderDown(True)                 # émet sliderPressed → la lecture se fige
            self.setValue(self._value_at(event.position().x()))
            self.sliderMoved.emit(self.value())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self.isSliderDown() and self.maximum() > self.minimum():
            self.setValue(self._value_at(event.position().x()))
            self.sliderMoved.emit(self.value())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self.setValue(self._value_at(event.position().x()))
            self.setSliderDown(False)                # émet sliderReleased → la lecture reprend ici
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _value_at(self, x: float) -> int:
        """Temps correspondant à une abscisse, borné aux extrémités de la piste.

        En lecture droite-gauche, la piste est inversée comme le dessin du QSlider :
        un clic à gauche place la lecture près de la fin.
        """
        span = self.maximum() - self.minimum()
        ratio = min(1.0, max(0.0, x / max(1, self.width())))
        if self.layoutDirection() == Qt.LayoutDirection.RightToLeft:
            ratio = 1.0 - ratio
        return self.minimum() + round(span * ratio)


_SeekSlider = SeekSlider                                   # ancien nom, conservé pour les importations existantes


class _AudioBus(QObject):
    """Volume et sourdine communs à tous les lecteurs : les deux aperçus d'une comparaison restent d'accord."""

    changed = Signal()
    _instance: "_AudioBus | None" = None

    def __init__(self) -> None:
        super().__init__()
        self.level = 100                                  # volume maximal par défaut
        self.muted = False

    @classmethod
    def instance(cls) -> "_AudioBus":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def set_level(self, level: int) -> None:
        level = max(0, min(100, int(level)))
        if level != self.level:
            self.level = level
            self.changed.emit()

    def set_muted(self, muted: bool) -> None:
        if bool(muted) != self.muted:
            self.muted = bool(muted)
            self.changed.emit()

    @property
    def gain(self) -> float:
        """Gain linéaire envoyé à Qt : la courbe carrée suit mieux l'oreille qu'un curseur linéaire."""
        return (self.level / 100.0) ** 2


class VideoPreview(QWidget):
    """Lecteur audio/vidéo dans la même case carrée que l'aperçu d'une photo.

    L'image est letterboxée dans le cadre ; les commandes sont posées en bas, en surimpression,
    si bien que les deux aperçus occupent exactement le même rectangle — aucun décalage quand on
    passe d'une photo à un média. Les fichiers audio partagent le même lecteur et la même
    timeline (QtMultimedia gère les deux) ; sans ce module, le widget affiche une explication
    au lieu de faire échouer la fenêtre entière.

    `volume_controls=True` ajoute un rail vertical « sourdine + volume » à droite de la case
    (Dedup, Tags, Rename) ; la valeur par défaut garde un lecteur sans rail. Volume et sourdine
    sont communs à tous les lecteurs.
    """

    BAR = 36                                          # hauteur des commandes en surimpression
    VOLUME_WIDTH = 22                                 # largeur du rail de volume, à droite de la case
    VOLUME_MAX_HEIGHT = 128                           # le curseur reste compact, même sur un grand aperçu
    ROW_SPACING = 3
    playbackStarted = Signal()                        # la lecture démarre : l'autre lecteur doit se mettre en pause

    def __init__(self, size: int = 260, parent: QWidget | None = None, *, volume_controls: bool = False) -> None:
        super().__init__(parent)
        self._size = size
        self._dragging = False
        self._source: Path | None = None
        self._is_audio = False
        self._got_frame = False
        self._failed = False
        self._cover_token = 0
        self._fallback_token = 0
        self._next_due = 0.0
        self._force_next_frame = True
        self._tasks: list[_PreviewTask] = []
        self._player = self._audio = self._sink = None
        # Image fixe de repli quand Qt ne décode aucune image (AV1 notamment).
        self._poster_signals = _PreviewSignals(self)
        self._poster_signals.done.connect(self._on_poster_loaded)
        self._frame_timer = QTimer(self)
        self._frame_timer.setSingleShot(True)
        self._frame_timer.timeout.connect(self._check_video_frames)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(self.ROW_SPACING)
        # La case reste centrée dans la colonne, y compris avec le rail de volume : une marge
        # gauche de la largeur du rail compense exactement le rail placé à droite.
        lay.addStretch(1)
        if volume_controls:
            lay.addSpacing(self.VOLUME_WIDTH + self.ROW_SPACING)
        self._box = QFrame(self)
        self._box.setObjectName("VideoPreview")
        self._box.setFixedSize(size, size)
        lay.addWidget(self._box, 0, Qt.AlignmentFlag.AlignTop)
        self.view = QLabel(self._box)
        self.view.setTextFormat(Qt.TextFormat.PlainText)
        self.view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.setWordWrap(True)
        self.view.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        # Commandes en surimpression : l'image garde toute la case et rien ne se décale.
        self._bar = QWidget(self._box)
        self._bar.setObjectName("VideoBar")
        bar = QHBoxLayout(self._bar)
        bar.setContentsMargins(4, 2, 6, 2)
        bar.setSpacing(6)
        self.play_btn = QPushButton()
        self.play_btn.setFixedWidth(scaled(32))
        self.play_btn.setIcon(icons.icon("play", "#ffffff", 16))
        self.play_btn.setIconSize(QSize(16, 16))
        self.play_btn.setToolTip(self.tr("Lire ou mettre en pause"))
        self.play_btn.setAccessibleName(self.tr("Lire ou mettre en pause"))
        self.slider = SeekSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.setToolTip(self.tr("Position dans le média"))
        self.time_label = QLabel("0:00 / 0:00")
        bar.addWidget(self.play_btn)
        bar.addWidget(self.slider, 1)
        bar.addWidget(self.time_label)
        self._bar.hide()

        # Rail de volume (facultatif), à droite de la case : la case garde sa taille exacte.
        self._vol_panel: QWidget | None = None
        self.mute_btn: QPushButton | None = None
        self.volume_slider: QSlider | None = None
        if volume_controls:
            self._vol_panel = QWidget(self)
            self._vol_panel.setFixedSize(self.VOLUME_WIDTH, size)
            # Même caché, le rail réserve sa place : passer d'une photo à un média ne décale rien.
            policy = self._vol_panel.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            self._vol_panel.setSizePolicy(policy)
            rail = QVBoxLayout(self._vol_panel)
            rail.setContentsMargins(0, 0, 0, 0)
            rail.setSpacing(4)
            self.mute_btn = QPushButton(self._vol_panel)
            self.mute_btn.setCheckable(True)
            self.mute_btn.setFixedSize(self.VOLUME_WIDTH, self.VOLUME_WIDTH)
            self.mute_btn.setIconSize(QSize(16, 16))
            self.mute_btn.setToolTip(self.tr("Couper ou rétablir le son"))
            self.volume_slider = NoWheelSlider(Qt.Orientation.Vertical, self._vol_panel)
            self.volume_slider.setRange(0, 100)
            self.volume_slider.setToolTip(self.tr("Volume"))
            self.volume_slider.setFixedWidth(self.VOLUME_WIDTH - 2)
            available = max(24.0, size - self.VOLUME_WIDTH - 4.0)
            volume_height = max(24.0, min(float(scaled(self.VOLUME_MAX_HEIGHT)), size * 0.52,
                                          available))
            self.volume_slider.setFixedHeight(round(volume_height))
            self.volume_slider.setValue(_AudioBus.instance().level)
            self.volume_slider.setAccessibleName(self.tr("Volume"))
            rail.addWidget(self.mute_btn, 0, Qt.AlignmentFlag.AlignHCenter)
            rail.addWidget(self.volume_slider, 0, Qt.AlignmentFlag.AlignHCenter)
            rail.addStretch(1)
            lay.addWidget(self._vol_panel, 0, Qt.AlignmentFlag.AlignTop)
            self.volume_slider.valueChanged.connect(self._sync_volume_icon)
            self.mute_btn.toggled.connect(self._sync_volume_icon)
            self._sync_volume_icon()
            self._vol_panel.hide()
        lay.addStretch(1)

        # Petit bandeau d'explication posé sur l'image de repli (codec non décodé par Qt).
        self._notice = QLabel(self._box)
        self._notice.setObjectName("VideoNotice")
        self._notice.setTextFormat(Qt.TextFormat.PlainText)
        self._notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._notice.setWordWrap(True)
        self._notice.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._notice.hide()

        if MULTIMEDIA_AVAILABLE:
            self._player = QMediaPlayer(self)
            self._audio = QAudioOutput(self)
            self._player.setAudioOutput(self._audio)
            self._sink = QVideoSink(self)
            self._player.setVideoSink(self._sink)
            self._sink.videoFrameChanged.connect(self._on_frame)
            self._player.positionChanged.connect(self._on_position)
            self._player.durationChanged.connect(self._on_duration)
            self._player.playbackStateChanged.connect(self._on_state)
            self._player.errorOccurred.connect(self._on_error)
            self.play_btn.clicked.connect(self.toggle)
            self.slider.sliderPressed.connect(self._drag_start)
            self.slider.sliderReleased.connect(self._drag_end)
            self.slider.sliderMoved.connect(self._seek)
            self._cover_signals = _PreviewSignals(self)
            self._cover_signals.done.connect(self._on_cover)
            bus = _AudioBus.instance()
            bus.changed.connect(self._sync_audio)
            if self.mute_btn is not None and self.volume_slider is not None:
                self.volume_slider.valueChanged.connect(bus.set_level)
                self.mute_btn.toggled.connect(bus.set_muted)
            self._sync_audio()
        else:
            self.play_btn.setEnabled(False)
            self.slider.setEnabled(False)
            self.view.setText(self.tr("Lecture vidéo indisponible\n(installez PySide6-Addons)"))

        self._style()
        # Méthode liée : la connexion tombe avec le widget, sans garder un lambda en vie.
        connect_theme(self, self._style)
        # Une méthode liée serait coupée avec le récepteur avant l'émission du signal.
        self.destroyed.connect(lambda *_args, widget=self: widget._invalidate_on_destroy())
        self._place()

    # ── API ──────────────────────────────────────────────────────────────────
    def source(self) -> Path | None:
        return self._source

    def has_failed(self) -> bool:
        """Vrai si la lecture du fichier courant a échoué (codec absent, fichier illisible…)."""
        return self._failed

    def is_playing(self) -> bool:
        return self._player is not None and self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

    def pause(self) -> None:
        if self._player is not None and self.is_playing():
            self._player.pause()

    def set_source(self, path: Path | str | None) -> None:
        """Charge le média et affiche sa première image (ou son nom), sans lancer la lecture."""
        if self._player is None:
            return
        if not path:
            self.stop()
            return
        self._source = Path(path)
        self._is_audio = self._source.suffix.lower() in AUDIO_EXT
        self._failed = False                              # une erreur précédente ne doit pas bloquer le fichier suivant
        self._fallback_token += 1
        self._cover_token += 1
        self._got_frame = False
        self._next_due = 0.0
        self._force_next_frame = True
        self._frame_timer.stop()
        self._notice.hide()
        self.play_btn.setEnabled(True)
        self.view.setPixmap(QPixmap())
        self.view.clear()
        # Un fichier audio n'a pas d'image : son nom occupe la case jusqu'à la pochette éventuelle.
        self.view.setText(self._source.name if self._is_audio else self.tr("Chargement…"))
        self.slider.setRange(0, 0)
        self.time_label.setText("0:00 / 0:00")
        self._player.setSource(QUrl.fromLocalFile(str(self._source)))
        self._player.pause()
        if self._is_audio:
            token = self._cover_token                     # pochette intégrée, chargée sans bloquer l'interface
            self._start_task(token, self._source, self._cover_signals,
                             lambda t=token: self._cover_token == t)
        else:
            # Laisse le temps à Qt de produire une première image ; sinon on passe au repli ffmpeg.
            self._frame_timer.start(2000)
        self._bar.show()
        self._bar.raise_()
        if self._vol_panel is not None:
            self._vol_panel.show()

    def toggle(self) -> None:
        if self._player is None or self._source is None or self._failed:
            return
        if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._player.pause()
        else:
            if self._player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
                self._player.setPosition(0)
            self._player.play()

    def stop(self) -> None:
        """Arrête la lecture, coupe le son et vide l'image (le fichier change)."""
        if self._player is not None:
            self._player.stop()
            self._player.setSource(QUrl())
        self._source = None
        self._is_audio = False
        self._failed = False
        self._got_frame = False
        self._fallback_token += 1
        self._cover_token += 1                            # une pochette en cours de chargement devient périmée
        self._next_due = 0.0
        self._force_next_frame = True
        self._frame_timer.stop()
        self._notice.hide()
        self.view.setPixmap(QPixmap())
        self.view.clear()
        self._bar.hide()
        if self._vol_panel is not None:
            self._vol_panel.hide()
        self.play_btn.setEnabled(self._player is not None)   # sans QtMultimedia, la lecture reste indisponible
        self._set_play_icon(False)
        self.slider.setRange(0, 0)
        self.time_label.setText("0:00 / 0:00")

    def hideEvent(self, event) -> None:  # noqa: N802
        """Quitter l'onglet ou l'aperçu coupe le son : pas de lecture invisible."""
        if self._player is not None:
            self._player.pause()
        super().hideEvent(event)

    # ── Interne ──────────────────────────────────────────────────────────────
    def _style(self, _name: str = "") -> None:
        self._box.setStyleSheet(
            f"QFrame#VideoPreview {{ background-color: {token('surface_sunken')}; "
            f"border: 1px solid {token('border')}; border-radius: 10px; }}")
        self.view.setStyleSheet(f"color: {token('muted')};")
        self._notice.setStyleSheet(
            f"QLabel#VideoNotice {{ background-color: rgba(0, 0, 0, 160); color: #ffffff; "
            f"border-radius: 6px; padding: 4px 6px; font-size: {caption_point_size():g}pt; }}")
        self._bar.setStyleSheet(
            "QWidget#VideoBar { background-color: rgba(0, 0, 0, 150); "
            "border-top-left-radius: 3px; border-top-right-radius: 3px; "
            "border-bottom-left-radius: 9px; border-bottom-right-radius: 9px; }"
            "QWidget#VideoBar QLabel { color: #ffffff; }"
            "QWidget#VideoBar QPushButton { color: #ffffff; background: transparent; border: none; "
            f"padding: 0; min-width: 32px; max-width: 32px; font-size: {caption_point_size():g}pt; }}"
            "QWidget#VideoBar QPushButton:hover { background: rgba(255, 255, 255, 50); border-radius: 4px; }")
        if self.mute_btn is not None:
            # Icône seule, sans cadre : le rail de volume reste discret à côté de l'image.
            self.mute_btn.setStyleSheet(
                "QPushButton { background: transparent; border: none; border-radius: 6px; padding: 0; }"
                f"QPushButton:hover {{ background-color: {token('secondary')}; }}")
        self._sync_volume_icon()

    def _place(self) -> None:
        """L'image remplit la case, les commandes se posent en bas."""
        rect = self._box.rect().adjusted(1, 1, -1, -1)
        self.view.setGeometry(rect)
        self._notice.setGeometry(rect.left() + 8, rect.top() + 8, max(0, rect.width() - 16), 56)
        self._bar.setGeometry(rect.left(), rect.bottom() + 1 - self.BAR, rect.width(), self.BAR)
        self._notice.raise_()
        self._bar.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place()

    def _sync_audio(self) -> None:
        """Applique volume et sourdine communs ; met à jour la ligne de volume sans boucle de signaux."""
        bus = _AudioBus.instance()
        if self._audio is not None:
            self._audio.setVolume(bus.gain)
            self._audio.setMuted(bus.muted)
        if self.volume_slider is not None and self.mute_btn is not None:
            self.volume_slider.blockSignals(True)
            self.mute_btn.blockSignals(True)
            self.volume_slider.setValue(bus.level)
            self.mute_btn.setChecked(bus.muted)
            self.volume_slider.blockSignals(False)
            self.mute_btn.blockSignals(False)
            self._sync_volume_icon()

    def _volume_icon_name(self) -> str:
        """Icône du rail : haut-parleur, moitié ou barré selon le niveau et la sourdine."""
        if self.mute_btn is not None and self.mute_btn.isChecked():
            return "volume-cross"
        level = self.volume_slider.value() if self.volume_slider is not None else 100
        if level == 0:
            return "volume-cross"
        return "volume-half" if level < 50 else "volume"

    def _sync_volume_icon(self) -> None:
        if self.mute_btn is not None:
            self.mute_btn.setIcon(icons.icon(self._volume_icon_name(), "text", 16))

    def _on_cover(self, token_: int, image: object, _text: str) -> None:
        if token_ != self._cover_token or not self._is_audio or self._failed:
            return                                        # résultat périmé
        if isinstance(image, QImage) and not image.isNull():
            fitted = image.scaled(self.view.width(), self.view.height(),
                                  Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            self.view.setText("")
            self.view.setPixmap(QPixmap.fromImage(fitted))
        # sans pochette : le nom du fichier reste affiché

    def _start_task(self, token_: int, path: Path, signals: _PreviewSignals,
                    is_current: Callable[[], bool]) -> None:
        """Lance une tâche d'aperçu et garde son événement de fin pour ``release()``."""
        task = _PreviewTask(token_, path, self._size, signals, is_current)
        _start_tracked_task(self._tasks, task)
        _pool().start(task)

    def wait_for_tasks(self, timeout: float = _RELEASE_TIMEOUT) -> None:
        """Attend (au plus ``timeout`` s) les seules tâches déjà démarrées, pour libérer le fichier."""
        self._fallback_token += 1
        self._cover_token += 1
        _wait_tracked_tasks(self._tasks, timeout)

    def _invalidate_on_destroy(self, *_args) -> None:
        self._fallback_token += 1
        self._cover_token += 1

    def _on_frame(self, frame: object) -> None:
        if self._is_audio:
            return                                        # la pochette reste affichée
        playing = self.is_playing()
        now = time.perf_counter()
        if playing:
            if (not self._force_next_frame
                    and now < self._next_due - _FRAME_SLACK):
                return                                    # cadence bornée ~30 i/s pendant la lecture
            self._next_due = max(self._next_due + _FRAME_MIN_INTERVAL,
                                 now + _FRAME_MIN_INTERVAL - _FRAME_SLACK)
        else:
            self._next_due = 0.0                          # en pause, aucune échéance ne s'accumule
        self._force_next_frame = False
        image = frame.toImage()
        if image.isNull():
            return
        self._got_frame = True
        self._frame_timer.stop()
        self._notice.hide()
        # Même largeur que la vignette d'une photo : l'image remplit la case (letterbox 16:9),
        # sans marge interne qui la faisait paraître plus petite que la photo.
        transform = (Qt.TransformationMode.FastTransformation if playing
                     else Qt.TransformationMode.SmoothTransformation)
        scaled = image.scaled(self.view.width(), self.view.height(),
                              Qt.AspectRatioMode.KeepAspectRatio, transform)
        self.view.setPixmap(QPixmap.fromImage(scaled))

    def _check_video_frames(self) -> None:
        """Aucune image reçue : Qt ne décode pas ce codec, on tente une image fixe ffmpeg."""
        if self._player is None or self._source is None or self._is_audio or self._got_frame:
            return
        # Même si Qt reste bloqué en « StalledMedia » (AV1), ffmpeg peut lire une image.
        # On retire tout de suite « Chargement… » : au pire l'extraction échoue et ce texte reste.
        self.view.setText(_unavailable())
        token = self._fallback_token
        self._start_task(token, self._source, self._poster_signals,
                         lambda: token == self._fallback_token and not self._got_frame)

    def _on_poster_loaded(self, token_: int, image: object, text: str) -> None:
        """Repli : image fixe ffmpeg + explication, au lieu d'un « Chargement… » sans fin."""
        if token_ != self._fallback_token or self._got_frame or self._source is None:
            return
        if isinstance(image, QImage) and not image.isNull():
            scaled = image.scaled(self.view.width(), self.view.height(),
                                  Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            self.view.setPixmap(QPixmap.fromImage(scaled))
            self._notice.setText(self.tr("Aperçu vidéo limité (codec non pris en charge)"))
            self._notice.show()
            self._notice.raise_()
            self._bar.raise_()
            return
        self.view.setText(text or _unavailable())

    def _on_position(self, ms: int) -> None:
        if not self._dragging:
            self.slider.setValue(ms)
        self.time_label.setText(f"{_clock(ms)} / {_clock(self.slider.maximum())}")

    def _on_duration(self, ms: int) -> None:
        self.slider.setRange(0, max(0, ms))
        self.time_label.setText(f"{_clock(self.slider.value())} / {_clock(ms)}")

    def _set_play_icon(self, playing: bool) -> None:
        """Icône vectorielle du bouton : lecture ou pause, jamais un glyphe texte."""
        self.play_btn.setIcon(icons.icon("pause" if playing else "play", "#ffffff", 16))

    def _on_state(self, state: object) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self._set_play_icon(playing)
        self.play_btn.setToolTip(self.tr("Mettre en pause") if playing else self.tr("Lire"))
        self._next_due = 0.0
        self._force_next_frame = True
        if playing:
            self.playbackStarted.emit()

    def _on_error(self, _error: object, message: str) -> None:
        self._failed = True
        self.play_btn.setEnabled(False)
        self.view.setPixmap(QPixmap())
        self._frame_timer.stop()
        self._notice.hide()
        self.view.setText(self.tr("Lecture impossible\n{reason}").format(reason=message or ""))
        log.warning("Aperçu média (%s) : %s", self._source, message)

    def _drag_start(self) -> None:
        self._dragging = True
        self._force_next_frame = True

    def _drag_end(self) -> None:
        self._dragging = False
        self._force_next_frame = True
        if self._player is not None:
            self._player.setPosition(self.slider.value())

    def _seek(self, value: int) -> None:
        self._force_next_frame = True
        self.time_label.setText(f"{_clock(value)} / {_clock(self.slider.maximum())}")


class OpenFileButton(QPushButton):
    """Ouvre le média courant dans l'application associée du système.

    « Ouvrir dans une application » pour un fichier audio, vidéo, image ou document,
    « Afficher le dossier » pour un type qu'on ne lance pas (exécutable, script, inconnu) :
    ouvrir un .exe reviendrait à exécuter un programme choisi par le fichier lui-même.
    """

    failed = Signal(str)                                  # message à journaliser par la fenêtre

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._path: Path | None = None
        self._target: Path | None = None
        self._reveal = False
        self.setToolTip(self.tr("Ouvre le fichier sélectionné dans l'application associée du système "
                                "(lecteur vidéo, visionneuse d'images, lecteur PDF…)."))
        self.clicked.connect(self._open)
        self.set_path(None)

    def path(self) -> Path | None:
        return self._path

    def set_path(self, path: Path | str | None) -> None:
        """Fichier à ouvrir ; `None` grise le bouton."""
        new_path = Path(path) if path else None
        if new_path is not None and new_path == self._path:
            return                                        # même fichier : ne pas relire le disque
        self._path = new_path
        open_target = self._resolve_openable(self._path)
        if open_target is not None:
            self._target = open_target
            self._reveal = False
        else:
            self._target = self._resolve_reveal(self._path)
            self._reveal = True
        self.setEnabled(self._target is not None)
        self.setText(self.tr("Afficher le dossier") if self._reveal and self._target is not None
                     else self.tr("Ouvrir dans une application"))

    @staticmethod
    def _resolve_openable(path: Path | None) -> Path | None:
        """Cible réelle (liens résolus) à ouvrir, ou None si son type n'est pas autorisé."""
        if path is None:
            return None
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        try:
            if target.is_file() and target.suffix.lower() in OPENABLE_EXTS:
                return target
        except OSError:
            return None
        return None

    @staticmethod
    def _resolve_reveal(path: Path | None) -> Path | None:
        if path is None:
            return None
        try:
            parent = path.parent
            return parent if parent.is_dir() else None
        except OSError:
            return None

    @staticmethod
    def _resolve(path: Path | None) -> Path | None:
        """Cible réelle ouvrable, sinon dossier parent à révéler (jamais un lien non autorisé)."""
        target = OpenFileButton._resolve_openable(path)
        if target is not None:
            return target
        return OpenFileButton._resolve_reveal(path)

    @staticmethod
    def _reveal_in_finder(path: Path) -> bool:
        """Révèle le fichier dans le Finder sans jamais ouvrir son dossier parent (paquet .app)."""
        with busy_cursor():
            exe = find_system_tool("open", allow_local=True) or "/usr/bin/open"
            try:
                result = subprocess.run(
                    [exe, "-R", str(path)], timeout=5, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                log.debug("Révélation Finder impossible (%s) : %s", path, exc)
                return False
            return getattr(result, "returncode", 0) == 0

    def _open(self) -> None:
        path = self._path
        if path is None:
            return
        # Le fichier a pu être remplacé depuis la sélection : on refait le contrôle ici.
        open_target = self._resolve_openable(path)
        if open_target is not None:
            self._target = open_target
            self._reveal = False
            ok = QDesktopServices.openUrl(QUrl.fromLocalFile(str(open_target)))
            failure_path = open_target
        else:
            self._target = self._resolve_reveal(path)
            self._reveal = True
            self.setEnabled(self._target is not None)
            if self._target is None:
                return
            self.setText(self.tr("Afficher le dossier"))
            failure_path = self._target
            if sys.platform == "darwin":
                ok = self._reveal_in_finder(path)
            else:
                ok = QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._target)))
        if not ok:
            self.failed.emit(self.tr("Impossible d'ouvrir : {target}").format(target=failure_path))
            plain_message(self.parentWidget(), QMessageBox.Icon.Warning,
                          self.tr("Ouverture impossible"),
                          self.tr("Aucune application n'est associée à ce fichier :\n{name}").format(
                              name=failure_path.name))


class ImagePreview(QWidget):
    """Aperçu fluide : chargement asynchrone, le précédent est invalidé, l'interface ne se fige jamais."""

    def __init__(self, size: int = 260, parent: QWidget | None = None, *, framed: bool = True) -> None:
        super().__init__(parent)
        self._size = size
        self._framed = framed
        self._token = 0
        self._tasks: list[_PreviewTask] = []
        self._signals = _PreviewSignals(self)
        self._signals.done.connect(self._on_loaded)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel()
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setFixedSize(size, size)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setWordWrap(True)
        lay.addWidget(self.label, 0, Qt.AlignmentFlag.AlignCenter)
        self._apply_style()
        # Méthode liée : la connexion tombe avec le widget, sans garder un lambda en vie.
        connect_theme(self, self._apply_style)
        # Une méthode liée serait coupée avec le récepteur avant l'émission du signal.
        self.destroyed.connect(lambda *_args, widget=self: widget._invalidate_on_destroy())

    def _apply_style(self, _name: str = "") -> None:
        if not self._framed:
            # Sans cadre : l'aperçu se fond dans le panneau (Dedup) au lieu d'une plaque grise.
            self.label.setStyleSheet(
                f"QLabel {{ background: transparent; border: none; color: {token('muted')}; padding: 8px; }}")
            return
        # Plaque creusée : elle doit se voir sur la carte dans les deux thèmes.
        self.label.setStyleSheet(
            f"QLabel {{ background-color: {token('surface_sunken')}; color: {token('muted')}; "
            f"border: 1px solid {token('border')}; border-radius: 10px; padding: 8px; }}")

    # ── API ──────────────────────────────────────────────────────────────────
    def show_image(self, path: str | Path) -> None:
        self._token += 1
        tok = self._token
        p = Path(path)
        self._reset_label_style()
        self.label.setPixmap(QPixmap())
        if not p.is_file():
            self.label.setText(_unavailable())
            return
        self.label.setText(self.tr("Chargement…"))
        task = _PreviewTask(tok, p, self._size, self._signals, lambda t=tok: self._token == t)
        _start_tracked_task(self._tasks, task)
        _pool().start(task)

    def wait_for_tasks(self, timeout: float = _RELEASE_TIMEOUT) -> None:
        """Attend (au plus ``timeout`` s) les seules tâches déjà démarrées, pour libérer le fichier."""
        self._token += 1
        _wait_tracked_tasks(self._tasks, timeout)

    def _invalidate_on_destroy(self, *_args) -> None:
        self._token += 1

    def show_text(self, text: str) -> None:
        self._token += 1                               # invalide tout chargement en cours
        self._reset_label_style()
        self.label.setPixmap(QPixmap())
        self.label.setText(text)

    def clear(self) -> None:
        self.show_text("")

    # ── Interne ──────────────────────────────────────────────────────────────
    def _on_loaded(self, token_: int, image: object, text: str) -> None:
        if token_ != self._token:
            return                                     # résultat périmé
        if isinstance(image, QImage) and not image.isNull():
            self.label.setText("")
            self.label.setPixmap(QPixmap.fromImage(image))
        elif text.startswith(TEXT_PREVIEW_MARK):
            self._show_snippet(text[len(TEXT_PREVIEW_MARK):])
        else:
            self._reset_label_style()
            self.label.setPixmap(QPixmap())
            self.label.setText(text or _unavailable())

    def _show_snippet(self, text: str) -> None:
        """Texte brut : police fixe, aligné en haut à gauche, sans retour à la ligne automatique."""
        font = fixed_font()
        font.setPointSizeF(max(7.0, font.pointSizeF() * 0.85))
        self.label.setFont(font)
        self.label.setWordWrap(False)
        self.label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.label.setPixmap(QPixmap())
        self.label.setText(text)

    def _reset_label_style(self) -> None:
        self.label.setFont(ui_font())
        self.label.setWordWrap(True)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)


PLAYABLE_EXT = VIDEO_EXT | AUDIO_EXT                   # ce que le lecteur intégré tente de lire


def _file_signature(path: Path) -> tuple[int, int, int, int] | None:
    """Signature d'un fichier pour éviter de recalculer un aperçu inchangé.

    La date de modification et la taille suffisent au cas courant ; l'inode et la date de
    changement détectent aussi un remplacement ou une réécriture à taille et mtime égales.
    """
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_ino


class MediaPreview(QWidget):
    """Aperçu d'un média : lecteur audio/vidéo (ou vignette) et ouverture externe.

    Le lecteur est celui de Tags, partagé par tous les outils : images et documents passent par
    la vignette, l'audio et la vidéo par la timeline. Le bouton « Ouvrir dans une application »
    reste discret (petite police, marge réduite), posé juste sous la timeline, et s'ajuste à la
    largeur de son libellé. Sans QtMultimedia (PySide6-Essentials seul), tout passe par la vignette.

    Demander le même fichier deux fois de suite ne relance pas le lecteur : Dedup rafraîchit son
    aperçu à chaque changement d'action (Garder / Supprimer) et la lecture en cours ne doit pas être
    coupée pour autant. `release()` arrête la lecture et lâche le fichier : à appeler avant de le
    déplacer ou le supprimer (Windows refuse de supprimer un fichier encore ouvert).
    """

    playbackStarted = Signal()                          # relayé du lecteur : l'autre aperçu se met en pause

    def __init__(self, size: int = 260, parent: QWidget | None = None, *, framed: bool = True,
                 volume_controls: bool = False) -> None:
        super().__init__(parent)
        self._current: Path | None = None
        self._image_signature: tuple[int, int, int, int] | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.image = ImagePreview(size, framed=framed)
        self.video = VideoPreview(size, volume_controls=volume_controls)
        self._image = self.image
        self._player: VideoPreview | None = self.video if MULTIMEDIA_AVAILABLE else None
        self._stack = QStackedWidget()
        self._stack.addWidget(self.image)
        self._stack.addWidget(self.video)
        lay.addWidget(self._stack)
        self.video.playbackStarted.connect(self.playbackStarted)
        self.open_btn = OpenFileButton(self)
        self.open_btn.setStyleSheet(
            f"QPushButton {{ font-size: {caption_point_size():g}pt; padding: 2px 8px; }}")
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch(1)
        row.addWidget(self.open_btn)
        row.addStretch(1)
        lay.addLayout(row)

    # ── API ──────────────────────────────────────────────────────────────────
    @staticmethod
    def is_playable(path: Path | str) -> bool:
        return Path(path).suffix.lower() in PLAYABLE_EXT

    def current_path(self) -> Path | None:
        return self._current

    def can_play(self) -> bool:
        """Vrai si le fichier affiché est dans le lecteur intégré et qu'il n'a pas échoué."""
        return (self._player is not None and self._stack.currentWidget() is self.video
                and self.video.source() is not None and not self.video.has_failed())

    def is_playing(self) -> bool:
        return self._player is not None and self.video.is_playing()

    def set_path(self, path: Path | str | None) -> None:
        """Audio et vidéo → lecteur intégré ; image, document ou autre → vignette."""
        if path is None:
            self.clear()
            return
        self.show_file(path)

    def show_file(self, path: str | Path) -> None:
        p = Path(path)
        if (self._current == p and self._image_signature is not None
                and self._stack.currentWidget() is self.image
                and _file_signature(p) == self._image_signature):
            return                                     # même fichier, même contenu, même aperçu
        self.open_btn.set_path(p)
        if self._player is not None and self.is_playable(p) and p.is_file():
            if self._current != p or self.video.source() != p:
                self.video.set_source(p)
            self._current = p
            self._image_signature = None
            self.image.clear()
            self._stack.setCurrentWidget(self.video)
            return
        self.video.stop()
        self._current = p
        self._image_signature = _file_signature(p)
        self._stack.setCurrentWidget(self.image)
        self.image.show_image(p)

    show_image = show_file                              # même point d'entrée que l'aperçu image

    def show_text(self, text: str) -> None:
        self.video.stop()
        self._current = None
        self._image_signature = None
        self._stack.setCurrentWidget(self.image)
        self.image.show_text(text)
        self.open_btn.set_path(None)

    def clear(self) -> None:
        self.show_text("")

    def toggle_playback(self) -> None:
        if self.can_play():
            self.video.toggle()

    def pause(self) -> None:
        if self._player is not None:
            self.video.pause()

    def release(self) -> None:
        """Arrête la lecture et lâche le fichier (avant de le déplacer, le supprimer ou fermer la fenêtre)."""
        with busy_cursor():
            self.video.stop()
            self._current = None
            self._image_signature = None
            self._stack.setCurrentWidget(self.image)
            self.image.clear()
            self.open_btn.set_path(None)
            # Une seule échéance bornée pour les deux aperçus : pas de gel cumulé de 4 s.
            deadline = time.monotonic() + _RELEASE_TIMEOUT
            self.video.wait_for_tasks(max(0.0, deadline - time.monotonic()))
            self.image.wait_for_tasks(max(0.0, deadline - time.monotonic()))
