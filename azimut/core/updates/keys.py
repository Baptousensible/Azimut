"""Clés publiques autorisées à signer le manifeste de mise à jour.

Une clé publique ne permet que de *vérifier* : la clé privée correspondante reste dans
``.secrets/`` en développement et dans le secret d'environnement GitHub ``release``
``AZIMUT_UPDATE_SIGNING_KEY`` pour la publication. Pour faire tourner la clé, générez-en une nouvelle, ajoutez son
identifiant ici (les anciennes releases restent vérifiables) puis mettez le secret à
jour. Ne supprimez jamais une clé encore utilisée par une version installée.
"""
from __future__ import annotations

# identifiant (16 premiers hexadécimaux du SHA-256 de la clé brute) → clé publique Ed25519 brute en base64.
# La clé privée associée n'est jamais dans le dépôt.
PUBLIC_KEYS: dict[str, str] = {
    "dd676563a2dbf3d3": "mbFvptQWjLRQRjZiqAZ01Srv2XXKd6yE6OVCjT2Zry8=",
}
