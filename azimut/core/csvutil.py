"""Neutralisation des cellules CSV (CWE-1236), partagée par les rapports Scope, Dedup et Rename.

Un nom de fichier ou de dossier qui commence par ``=``, ``+``, ``-``, ``@``, une tabulation ou un
retour chariot est interprété comme une formule par Excel et LibreOffice. Une apostrophe en tête force
le tableur à afficher le texte tel quel. Un seul propriétaire pour cette règle évite que les trois
rapports divergent.
"""
from __future__ import annotations

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(cell: str) -> str:
    """Préfixe une apostrophe devant une valeur interprétable comme formule par un tableur.

    Une valeur commençant déjà par une apostrophe est doublée pour que ``csv_unescape``
    puisse inverser exactement la transformation (chemins du journal de quarantaine).
    """
    if cell.startswith(FORMULA_PREFIXES) or cell.startswith("'"):
        return "'" + cell
    return cell


def csv_unescape(cell: str) -> str:
    """Inverse exactement ``csv_safe`` (y compris pour un texte commençant par une apostrophe)."""
    if cell.startswith("''") or (cell.startswith("'") and cell[1:].startswith(FORMULA_PREFIXES)):
        return cell[1:]
    return cell
