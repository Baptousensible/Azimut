"""Préparation des images d'Azimut Convert (Pillow, pillow-heif et rawpy facultatifs).

ffmpeg ne décode ni les RAW, ni toujours le HEIC, et n'applique pas l'orientation EXIF : ces images sont
d'abord développées par Pillow dans un PNG temporaire, que ffmpeg encode ensuite. Les images à plusieurs
images (GIF, APNG, WebP animé, TIFF multi-pages, AVIF animé) ne sont jamais converties (une seule image
serait conservée) : elles sont copiées telles quelles.
"""
from __future__ import annotations

import os
import stat
import tempfile
import threading
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from azimut.core import native
from azimut.core.image_limits import MAX_IMAGE_PIXELS, pixels_exceed
from azimut.modules.convert.profiles import RAW_EXTS

HEIF_EXTS = frozenset({".heic", ".heif"})
MULTIFRAME_EXTS = frozenset({".gif", ".tif", ".tiff", ".png", ".webp", ".avif", ".heic", ".heif"})
ORIENTATION_TAG = 0x0112
# Au plus deux décodages/écritures Pillow lourds en même temps (CVT-11) : une image de 100 Mpx
# occupe ~300 Mo en RGB, quatre en parallèle dépassaient la RAM d'une machine de 8 Go.
PILLOW_MAX_PARALLEL = 2
PILLOW_HEADER_MAX_PARALLEL = max(4, PILLOW_MAX_PARALLEL * 2)
_PILLOW_SLOTS = threading.BoundedSemaphore(PILLOW_MAX_PARALLEL)
_PILLOW_HEADER_SLOTS = threading.BoundedSemaphore(PILLOW_HEADER_MAX_PARALLEL)
# En-têtes légers : ces formats ne décodent pas l'image dans getexif (contrairement à PNG).
_HEADER_EXTS = frozenset({".jpg", ".jpeg", ".jpe", ".jfif", ".bmp", ".gif"})
# La borne MAX_IMAGE_PIXELS vient de ``azimut.core.image_limits`` (partagée avec les aperçus).
# Marques ISO BMFF d'un HEIF/HEIC ; AVIF partage « mif1 » et ne doit jamais être pris pour un HEIC.
_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1"})
_AVIF_BRANDS = frozenset({b"avif", b"avis"})
# Formats Pillow acceptés selon l'extension : un EPS ou un PostScript renommé « .tif » ne doit jamais
# atteindre son décodeur (Ghostscript). On complète le registre Pillow par cette table pour les
# plugins optionnels (HEIC, AVIF, JXL) qui ne s'enregistrent qu'à l'import.
_PILLOW_FORMAT_BY_EXT = {
    ".jpg": "JPEG", ".jpeg": "JPEG", ".jpe": "JPEG", ".jfif": "JPEG",
    ".png": "PNG", ".webp": "WEBP", ".tif": "TIFF", ".tiff": "TIFF",
    ".gif": "GIF", ".bmp": "BMP", ".dib": "BMP", ".qoi": "QOI",
    ".jp2": "JPEG2000", ".j2k": "JPEG2000", ".jpx": "JPEG2000",
    ".jpm": "JPEG2000", ".mj2": "JPEG2000", ".heic": "HEIF", ".heif": "HEIF",
    ".avif": "AVIF", ".jxl": "JXL",
}
# Clés ``im.info`` qui portent des métadonnées privées (jamais le profil ICC).
_PILLOW_METADATA_KEYS = frozenset({
    "exif", "xmp", "xml", "comment", "photoshop", "iptc", "exif_ifd", "gps_ifd",
    "interop_ifd", "maker_note", "adobe", "adobe_cm", "date:create", "date:modify",
})


def _pillow_formats(path: Path) -> tuple[str, ...]:
    """Formats Pillow autorisés pour l'extension de ``path`` (vide si inconnu/indisponible)."""
    ext = Path(path).suffix.lower()
    if ext in HEIF_EXTS:
        heif_available()                               # enregistre l'opener HEIF avant tout Image.open
    try:
        from PIL import Image
        Image.init()
        fmt = Image.registered_extensions().get(ext) or _PILLOW_FORMAT_BY_EXT.get(ext)
        if not fmt:
            return ()
        fmt = str(fmt).upper()
        if fmt not in Image.OPEN:
            Image.init()
        return (fmt,) if fmt in Image.OPEN else ()
    except Exception:  # noqa: BLE001 - Pillow absent ou plugin en échec
        return ()


def _strip_pillow_metadata(im) -> None:
    """Retire EXIF, XMP et commentaires en mémoire, sans toucher au profil couleur ICC."""
    info = getattr(im, "info", None)
    if isinstance(info, dict):
        for key in list(info):
            low = str(key).lower()
            if low in _PILLOW_METADATA_KEYS or low.startswith(("exif", "xmp")) or "xml:com.adobe.xmp" in low:
                info.pop(key, None)
    if getattr(im, "_exif", None) is not None:
        vars(im)["_exif"] = None                         # garde l'attribut attendu par Image.getexif()


def _normalise_mode(im, *, for_png: bool = True):
    """Mode de sortie fidèle : garde transparence et 16 bits pour le PNG, sans écrêtage."""
    mode = im.mode
    if mode == "RGBA":
        return im
    if mode in ("LA", "La", "PA", "RGBa"):
        return im.convert("RGBA")
    if mode in ("P", "L", "RGB") and "transparency" in getattr(im, "info", {}):
        return im.convert("RGBA")
    if mode in ("RGB", "L"):
        return im
    if mode in ("I;16", "I;16L", "I;16B"):
        if for_png:
            return im
        wide = im.convert("I")
        lo, hi = wide.getextrema()
        span = float(hi - lo) if hi != lo else 1.0
        return wide.point(lambda v: (v - lo) * 255.0 / span).convert("L")
    if mode == "P":
        return im.convert("RGB")
    if mode == "1":
        return im.convert("L")
    if mode == "I":
        lo, hi = im.getextrema()
        if for_png and lo >= 0 and hi <= 65535:
            return im.convert("I;16")
        span = float(hi - lo) if hi != lo else 1.0
        return im.point(lambda v: (v - lo) * 255.0 / span).convert("L")
    if mode == "F":
        lo, hi = im.getextrema()
        span = float(hi - lo) if hi != lo else 1.0
        return im.convert("I").point(lambda v: (v - lo) * 255.0 / span).convert("L")
    return im.convert("RGB")


def _configure_pillow(Image) -> None:
    """Applique la borne de décodage si Pillow n'en a pas une plus stricte."""
    limit = getattr(Image, "MAX_IMAGE_PIXELS", None)
    if limit is None or limit > MAX_IMAGE_PIXELS:
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


def _check_image_pixels(Image, size: tuple[int, int]) -> None:
    """Refuse une image dont le nombre de pixels dépasse la borne explicite."""
    try:
        width, height = int(size[0]), int(size[1])
    except (TypeError, ValueError, OverflowError):
        return
    if pixels_exceed(width, height):
        raise Image.DecompressionBombError(
            f"{width}×{height} = {width * height:,} pixels (limite {MAX_IMAGE_PIXELS:,})".replace(",", " "))


def looks_like_heif(path: Path) -> bool:
    """Vrai si les premiers octets forment un conteneur ISO BMFF HEIC/HEIF (pas AVIF).

    Contrôle volontairement borné et sans décodage : un fichier renommé ``.heic`` ou un AVIF
    ne doit jamais être copié comme « déjà au format HEIC ».
    """
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size < 16:
            return False
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    if len(head) < 16 or head[4:8] != b"ftyp":
        return False
    try:
        box_size = int.from_bytes(head[0:4], "big")
    except ValueError:
        return False
    end = min(len(head), box_size if box_size >= 16 else len(head))
    if end < 16:
        return False
    brands = [head[8:12]]
    for off in range(16, end - 3, 4):
        brands.append(head[off:off + 4])
    if any(brand in _AVIF_BRANDS for brand in brands):
        return False
    return any(brand in _HEIF_BRANDS for brand in brands)

_heif_state: bool | None = None


def heif_available() -> bool:
    """pillow-heif est installé (et enregistré auprès de Pillow)."""
    global _heif_state
    if _heif_state is None:
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
            _heif_state = True
        except Exception:  # noqa: BLE001 - paquet absent ou binaire incompatible
            _heif_state = False
    return _heif_state


def raw_available() -> bool:
    try:
        import rawpy  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def pillow_available() -> bool:
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


def optional_support() -> dict[str, bool]:
    return {"pillow": pillow_available(), "heif": heif_available(), "raw": raw_available()}


def _slot_for(path: Path | None, *, header: bool = False):
    if header and path is not None and Path(path).suffix.lower() in _HEADER_EXTS:
        return _PILLOW_HEADER_SLOTS
    return _PILLOW_SLOTS


@contextmanager
def _pillow_slot(path: Path | None = None, *, cancel: Callable[[], bool] | None = None,
                  header: bool = False):
    """Réserve un emplacement Pillow, en restant annulable pendant l'attente."""
    slots = _slot_for(path, header=header)
    while not slots.acquire(timeout=0.2):
        if cancel is not None and cancel():
            raise InterruptedError("attente d'un emplacement Pillow annulée")
    try:
        if cancel is not None and cancel():
            raise InterruptedError("attente d'un emplacement Pillow annulée")
        yield
    finally:
        slots.release()


def pillow_slot(*, cancel: Callable[[], bool] | None = None):
    """Emplacement Pillow lourd (développement/écriture d'image), annulable pendant l'attente."""
    return _pillow_slot(None, cancel=cancel)


def is_multiframe(path: Path, *, cancel: Callable[[], bool] | None = None) -> bool:
    """Image à plusieurs images (GIF, APNG, WebP animé, TIFF multi-pages, AVIF animé)."""
    ext = Path(path).suffix.lower()
    if ext not in MULTIFRAME_EXTS or not pillow_available():
        return False
    if ext in HEIF_EXTS:
        heif_available()                               # le premier HEIC ne doit pas être classé simple
    if cancel is not None and cancel():
        raise InterruptedError("attente d'un emplacement Pillow annulée")
    probe = native.image_probe(path)
    if probe is not None:
        width, height, _orientation, multiframe = probe
        if multiframe is not None:
            if width > 0 and height > 0 and width * height > MAX_IMAGE_PIXELS:
                return False
            return bool(multiframe)
    try:
        from PIL import Image
        _configure_pillow(Image)
        with _pillow_slot(path, cancel=cancel):
            with Image.open(path, formats=_pillow_formats(path)) as im:
                _check_image_pixels(Image, im.size)
                return int(getattr(im, "n_frames", 1) or 1) > 1
    except InterruptedError:
        raise
    except Exception:  # noqa: BLE001 - fichier illisible : ffmpeg tranchera
        return False


VERIFY_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic", ".heif", ".tif", ".tiff",
                         ".bmp", ".qoi", ".jxl", ".jp2"})


def verifiable_image(path: Path) -> bool:
    """Vrai si Pillow sait réellement ouvrir ce format dans cet environnement (plugin présent).

    Sans plugin AVIF/HEIC/JXL, ``verify_image`` accepte sans contrôler : l'appelant ne doit alors
    pas compter ce fichier comme « vérifié ».
    """
    if not pillow_available():
        return False
    ext = Path(path).suffix.lower()
    if ext not in VERIFY_EXTS:
        return False
    if ext in HEIF_EXTS:
        heif_available()
    try:
        from PIL import Image
        _configure_pillow(Image)
        return ext in Image.registered_extensions()
    except Exception:  # noqa: BLE001 - plugin en échec : format non contrôlable
        return False


def verify_image(path: Path, *, deep: bool = False,
                 cancel: Callable[[], bool] | None = None) -> str | None:
    """Contrôle une image produite : None si lisible, sinon le motif du rejet.

    Par défaut, `verify()` lit la structure sans décoder tous les pixels (rapide après conversion).
    Avec ``deep=True`` (bouton « Vérifier la sortie »), les pixels sont décodés pour détecter une
    troncature ou des données corrompues que l'en-tête seul ne révèle pas. Un format que ce Pillow
    ne sait pas ouvrir (JXL, JP2, QOI…) n'est pas contrôlé : on ne bloque jamais un fichier valide
    faute de plugin.
    """
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            return "fichier vide ou non régulier"
    except OSError as exc:
        return str(exc)
    if not verifiable_image(path):
        return None
    try:
        from PIL import Image
        _configure_pillow(Image)
        formats = _pillow_formats(path)
        with _pillow_slot(cancel=cancel):
            if deep and Path(path).suffix.lower() != ".png":
                # load() décode les pixels et détecte les mêmes troncatures que verify() pour ces formats.
                with Image.open(path, formats=formats) as im:
                    _check_image_pixels(Image, im.size)
                    im.load()
            else:
                with Image.open(path, formats=formats) as im:
                    _check_image_pixels(Image, im.size)
                    im.verify()
                if deep:
                    with Image.open(path, formats=formats) as im:
                        _check_image_pixels(Image, im.size)
                        im.load()
    except InterruptedError:
        raise
    except NotImplementedError:
        return None
    except Exception as exc:  # noqa: BLE001 - fichier corrompu ou tronqué
        return str(exc)
    return None


def needs_pillow(path: Path, *, cancel: Callable[[], bool] | None = None) -> bool:
    """Vrai pour RAW, HEIC/HEIF (si pillow-heif est là), TIFF, ou orientation EXIF différente de 1."""
    ext = path.suffix.lower()
    if ext in RAW_EXTS:
        return True
    if ext in HEIF_EXTS:
        return heif_available()
    if ext in {".tif", ".tiff"}:
        return pillow_available()
    if not pillow_available():
        return False
    if cancel is not None and cancel():
        raise InterruptedError("attente d'un emplacement Pillow annulée")
    probe = native.image_probe(path)
    if probe is not None:
        width, height, orientation, _multiframe = probe
        if pixels_exceed(width, height):
            return False
        return orientation != 1
    try:
        from PIL import Image
        _configure_pillow(Image)
        with _pillow_slot(path, cancel=cancel, header=True):
            with Image.open(path, formats=_pillow_formats(path)) as im:
                _check_image_pixels(Image, im.size)
                return im.getexif().get(ORIENTATION_TAG, 1) != 1
    except InterruptedError:
        raise
    except Exception:  # noqa: BLE001 - illisible, format refusé ou image trop grande
        return False


def image_size(path: Path, *, cancel: Callable[[], bool] | None = None) -> tuple[int, int] | None:
    """Dimensions (largeur, hauteur) de l'image, ou None si Pillow ne peut pas l'ouvrir.

    Une image au-delà de la borne de pixels lève ``DecompressionBombError`` : l'appelant doit la
    refuser au lieu de l'envoyer telle quelle à FFmpeg.
    """
    if not pillow_available():
        return None
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return None
    _configure_pillow(Image)
    try:
        with _pillow_slot(path, cancel=cancel, header=True):
            with Image.open(path, formats=_pillow_formats(path)) as im:
                _check_image_pixels(Image, im.size)
                return int(im.width), int(im.height)
    except InterruptedError:
        raise
    except Image.DecompressionBombError:
        raise
    except Exception:  # noqa: BLE001 - fichier illisible : ffmpeg tranchera
        return None


def image_info(path: Path, *, cancel: Callable[[], bool] | None = None
               ) -> tuple[tuple[int, int] | None, bool]:
    """Dimensions et besoin du PNG temporaire Pillow, en une seule ouverture du fichier.

    Le second élément suit la règle de ``needs_pillow`` : RAW, HEIC/HEIF disponible, TIFF, ou
    orientation EXIF différente de 1. Une image au-delà de la borne de pixels lève
    ``DecompressionBombError`` comme ``image_size``.
    """
    ext = Path(path).suffix.lower()
    special = ext in RAW_EXTS or ext in HEIF_EXTS or ext in {".tif", ".tiff"}
    if ext in RAW_EXTS:
        needs = True
    elif ext in HEIF_EXTS:
        needs = heif_available()
    elif ext in {".tif", ".tiff"}:
        needs = pillow_available()
    else:
        needs = False
    if not pillow_available():
        return None, needs
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return None, needs
    _configure_pillow(Image)
    if not special:
        if cancel is not None and cancel():
            raise InterruptedError("attente d'un emplacement Pillow annulée")
        probe = native.image_probe(path)
        if probe is not None:
            width, height, orientation, _multiframe = probe
            _check_image_pixels(Image, (width, height))
            return (int(width), int(height)), orientation != 1
    try:
        with _pillow_slot(path, cancel=cancel, header=True):
            with Image.open(path, formats=_pillow_formats(path)) as im:
                _check_image_pixels(Image, im.size)
                size = (int(im.width), int(im.height))
                if not special:
                    try:
                        needs = im.getexif().get(ORIENTATION_TAG, 1) != 1
                    except Exception:  # noqa: BLE001 - EXIF illisible : les dimensions restent valides
                        needs = False
                return size, needs
    except InterruptedError:
        raise
    except Image.DecompressionBombError:
        raise
    except Exception:  # noqa: BLE001 - fichier illisible ou format refusé
        return None, needs


def develop_image(path: Path, *, strip_metadata: bool = False, for_png: bool = True):
    """Ouvre et développe une image (RAW compris), en appliquant l'orientation EXIF.

    L'appelant tient un emplacement Pillow (``pillow_slot``). Le résultat est une image
    Pillow en mémoire, sans fichier intermédiaire.
    """
    from PIL import Image, ImageOps

    _configure_pillow(Image)
    ext = path.suffix.lower()
    if ext in RAW_EXTS:
        if not raw_available():
            raise RuntimeError("rawpy non installé (pip install rawpy) : RAW non pris en charge")
        import rawpy
        with rawpy.imread(str(path)) as raw:
            # Lire les dimensions avant tout développement complet (rawpy.postprocess alloue
            # la matrice de pixels) : même garde que pour les images Pillow (REV-R6).
            sizes = getattr(raw, "sizes", None)
            width = int(getattr(sizes, "width", 0) or 0)
            height = int(getattr(sizes, "height", 0) or 0)
            if pixels_exceed(width, height):
                raise RuntimeError(
                    f"image trop grande pour être décodée ({width}×{height} = {width * height:,} pixels "
                    f"(limite {MAX_IMAGE_PIXELS:,}))".replace(",", " "))
            rgb = raw.postprocess(use_camera_wb=True, output_color=rawpy.ColorSpace.sRGB, no_auto_bright=True)
        im = Image.fromarray(rgb)
        del rgb                                            # libère la matrice rawpy pendant l'écriture
        src = None
    else:
        if ext in HEIF_EXTS and not heif_available():
            raise RuntimeError("pillow-heif non installé (pip install pillow-heif) : HEIC non pris en charge")
        src = None
        try:
            src = Image.open(path, formats=_pillow_formats(path))
            _check_image_pixels(Image, src.size)
            # in_place évite une copie complète des pixels ; l'image est entièrement chargée.
            try:
                transposed = ImageOps.exif_transpose(src, in_place=True)
            except TypeError as exc:                    # Pillow ancien ou doublure de test sans in_place
                if "in_place" not in str(exc):
                    raise
                transposed = ImageOps.exif_transpose(src)
            im = src if transposed is None else transposed
            src.load()
            if im is not src:
                im.load()
        except Image.DecompressionBombError as exc:
            if src is not None:
                src.close()
            raise RuntimeError(f"image trop grande pour être décodée ({exc})") from exc
        except BaseException:
            if src is not None:
                src.close()
            raise
    try:
        im = _normalise_mode(im, for_png=for_png)
        if strip_metadata:
            _strip_pillow_metadata(im)
        if src is not None and im is not src:
            src.close()
        elif src is not None and getattr(src, "fp", None) is not None:
            src.fp.close()                                 # fichier fermé, pixels déjà en mémoire
            src.fp = None
    except BaseException:
        if src is not None:
            src.close()
        raise
    return im


def _heic_info(im) -> None:
    """Ne garde dans ``im.info`` que ce que le PNG intermédiaire transmettait déjà."""
    info = getattr(im, "info", None)
    if not isinstance(info, dict):
        return
    for key in list(info):
        if str(key).lower() not in ("icc_profile", "exif", "transparency", "dpi"):
            info.pop(key, None)


def save_heic_image(im, target: Path, quality: int = 80, *, strip_metadata: bool = False) -> None:
    """Écrit en HEIC une image déjà développée (Pillow), sans PNG intermédiaire."""
    if im.mode not in ("RGB", "RGBA", "L"):
        im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
    if strip_metadata:
        _strip_pillow_metadata(im)
    _heic_info(im)
    im.save(target, format="HEIF", quality=max(0, min(100, int(quality))))


def save_heic(source: Path, target: Path, quality: int = 80, *, strip_metadata: bool = False) -> None:
    """Écrit `source` en HEIC avec Pillow (pillow-heif), en appliquant l'orientation EXIF.

    Avec ``strip_metadata``, EXIF/XMP sont retirés de l'image en mémoire avant l'écriture : le
    profil ICC est conservé, mais ni date, ni GPS, ni appareil ne partent dans le HEIC.
    """
    with _pillow_slot():
        im = develop_image(source, strip_metadata=strip_metadata, for_png=False)
        save_heic_image(im, target, quality, strip_metadata=strip_metadata)


def prepare_png(path: Path, tmp_dir: Path | None = None, *, strip_metadata: bool = False,
                cancel: Callable[[], bool] | None = None) -> Path:
    """Développe `path` en PNG temporaire (à supprimer par l'appelant). RuntimeError si impossible.

    Un sémaphore global limite à deux décodages Pillow simultanés (CVT-11). Avec
    ``strip_metadata``, EXIF/XMP sont retirés avant l'écriture du PNG intermédiaire.
    """
    with _pillow_slot(cancel=cancel):
        return _prepare_png(path, tmp_dir, strip_metadata=strip_metadata)


def _prepare_png(path: Path, tmp_dir: Path | None = None, *, strip_metadata: bool = False) -> Path:
    im = develop_image(path, strip_metadata=strip_metadata, for_png=True)
    if tmp_dir is not None:
        tmp_dir.mkdir(parents=True, exist_ok=True)
    # Nom conforme au motif des temporaires (`.…<12 hex>.part.png`) : un arrêt forcé laisse un fichier
    # que « Vérifier la sortie » signale et propose de supprimer, sans jamais le confondre avec une sortie.
    token = uuid.uuid4().hex[:12]
    fd, tmp = tempfile.mkstemp(prefix=".azimut-png-", suffix=f".{token}.part.png",
                               dir=str(tmp_dir) if tmp_dir else None)
    # Écriture sur le descripteur déjà ouvert (jamais par le chemin) : un lien planté entre
    # la création et l'enregistrement ne peut pas détourner l'écriture.
    try:
        handle = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        Path(tmp).unlink(missing_ok=True)
        raise
    try:
        with handle:
            im.save(handle, format="PNG", compress_level=1)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp)
