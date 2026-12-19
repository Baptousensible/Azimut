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
from pathlib import Path

from azimut.core import native
from azimut.core.image_limits import MAX_IMAGE_PIXELS, pixels_exceed
from azimut.modules.convert.profiles import RAW_EXTS

HEIF_EXTS = frozenset({".heic", ".heif"})
MULTIFRAME_EXTS = frozenset({".gif", ".tif", ".tiff", ".png", ".webp", ".avif"})
ORIENTATION_TAG = 0x0112
# Au plus deux décodages/écritures Pillow lourds en même temps (CVT-11) : une image de 100 Mpx
# occupe ~300 Mo en RGB, quatre en parallèle dépassaient la RAM d'une machine de 8 Go.
PILLOW_MAX_PARALLEL = 2
_PILLOW_SLOTS = threading.BoundedSemaphore(PILLOW_MAX_PARALLEL)
# La borne MAX_IMAGE_PIXELS vient de ``azimut.core.image_limits`` (partagée avec les aperçus).
# Marques ISO BMFF d'un HEIF/HEIC ; AVIF partage « mif1 » et ne doit jamais être pris pour un HEIC.
_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1"})
_AVIF_BRANDS = frozenset({b"avif", b"avis"})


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


def is_multiframe(path: Path) -> bool:
    """Image à plusieurs images (GIF, APNG, WebP animé, TIFF multi-pages, AVIF animé)."""
    if path.suffix.lower() not in MULTIFRAME_EXTS or not pillow_available():
        return False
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
        with _PILLOW_SLOTS:
            with Image.open(path) as im:
                _check_image_pixels(Image, im.size)
                return int(getattr(im, "n_frames", 1) or 1) > 1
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
    try:
        from PIL import Image
        _configure_pillow(Image)
        return ext in Image.registered_extensions()
    except Exception:  # noqa: BLE001 - plugin en échec : format non contrôlable
        return False


def verify_image(path: Path, *, deep: bool = False) -> str | None:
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
        with _PILLOW_SLOTS:
            with Image.open(path) as im:
                _check_image_pixels(Image, im.size)
                im.verify()
            if deep:
                with Image.open(path) as im:
                    _check_image_pixels(Image, im.size)
                    im.load()
    except NotImplementedError:
        return None
    except Exception as exc:  # noqa: BLE001 - fichier corrompu ou tronqué
        return str(exc)
    return None


def needs_pillow(path: Path) -> bool:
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
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.getexif().get(ORIENTATION_TAG, 1) != 1
    except Exception:  # noqa: BLE001
        return False


def image_size(path: Path) -> tuple[int, int] | None:
    """Dimensions (largeur, hauteur) de l'image, ou None si Pillow ne peut pas l'ouvrir."""
    if not pillow_available():
        return None
    try:
        from PIL import Image
        _configure_pillow(Image)
        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:  # noqa: BLE001 - fichier illisible : ffmpeg tranchera
        return None


def save_heic(source: Path, target: Path, quality: int = 80) -> None:
    """Écrit `source` en HEIC avec Pillow (pillow-heif), en appliquant l'orientation EXIF."""
    from PIL import Image, ImageOps

    _configure_pillow(Image)
    with _PILLOW_SLOTS:
        with Image.open(source) as src:
            _check_image_pixels(Image, src.size)
            im = ImageOps.exif_transpose(src)
            im.load()
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            if im.mode == "L":
                im = im.convert("RGB")
            im.save(target, format="HEIF", quality=max(0, min(100, int(quality))))


def prepare_png(path: Path, tmp_dir: Path | None = None) -> Path:
    """Développe `path` en PNG temporaire (à supprimer par l'appelant). RuntimeError si impossible.

    Un sémaphore global limite à deux décodages Pillow simultanés (CVT-11).
    """
    with _PILLOW_SLOTS:
        return _prepare_png(path, tmp_dir)


def _prepare_png(path: Path, tmp_dir: Path | None = None) -> Path:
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
    else:
        if ext in HEIF_EXTS and not heif_available():
            raise RuntimeError("pillow-heif non installé (pip install pillow-heif) : HEIC non pris en charge")
        try:
            with Image.open(path) as src:
                _check_image_pixels(Image, src.size)
                im = ImageOps.exif_transpose(src)
                im.load()
        except Image.DecompressionBombError as exc:
            raise RuntimeError(f"image trop grande pour être décodée ({exc})") from exc
    if im.mode not in ("RGB", "RGBA", "L"):
        im = im.convert("RGB")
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
            im.save(handle, format="PNG")
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp)
