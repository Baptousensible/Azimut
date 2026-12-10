"""Neutralisation des cellules CSV (CWE-1236), partagée par les rapports Scope, Dedup et Rename.

Un nom de fichier ou de dossier qui commence par ``=``, ``+``, ``-``, ``@``, une tabulation ou un
retour chariot est interprété comme une formule par Excel et LibreOffice. Une apostrophe en tête force
le tableur à afficher le texte tel quel. Un seul propriétaire pour cette règle évite que les trois
rapports divergent.
"""
from __future__ import annotations

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(cell: str) -> str:
    """Préfixe une apostrophe devant une valeur interprétable comme formule par un tableur."""
    return "'" + cell if cell.startswith(FORMULA_PREFIXES) else cell
