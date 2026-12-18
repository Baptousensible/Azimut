"""Clés publiques autorisées à signer le manifeste de mise à jour.

Une clé publique ne permet que de *vérifier* : la clé privée correspondante reste dans
``.secrets/`` en développement et dans le secret d'environnement GitHub ``release``
``AZIMUT_UPDATE_SIGNING_KEY`` pour la publication.

Rotation en deux temps (obligatoire) :
1. Publier une version qui ajoute la nouvelle clé publique ici tout en signant encore
   avec l'ancienne clé. Les clients installés l'acceptent et apprennent la nouvelle clé.
2. Changer le secret ``AZIMUT_UPDATE_SIGNING_KEY`` pour la nouvelle clé, passer
   ``--key-id`` du workflow à son identifiant, et définir éventuellement le secret
   ``AZIMUT_UPDATE_PREVIOUS_SIGNING_KEY`` (ancienne clé) le temps de l'adoption : le
   manifeste garde les champs historiques ``key_id``/``signature`` signés par l'ancienne
   clé et ajoute la nouvelle dans ``signatures``. Les clients ≤ 0.3.3, qui ignorent les
   champs inconnus, valident l'ancienne signature ; les nouveaux valident la nouvelle.
3. Après adoption, retirer l'ancien secret puis l'ancienne clé publique de ce fichier.
Ne supprimez jamais une clé encore utilisée par une version installée.
"""
from __future__ import annotations

# identifiant (16 premiers hexadécimaux du SHA-256 de la clé brute) → clé publique Ed25519 brute en base64.
# La clé privée associée n'est jamais dans le dépôt.
PUBLIC_KEYS: dict[str, str] = {
    "dd676563a2dbf3d3": "mbFvptQWjLRQRjZiqAZ01Srv2XXKd6yE6OVCjT2Zry8=",
}
