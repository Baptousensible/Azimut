"""Clés publiques autorisées à signer le manifeste de mise à jour.

Une clé publique ne permet que de *vérifier* : la clé privée correspondante reste dans
``.secrets/`` en développement et dans des secrets d'environnement GitHub.
``verify_signature`` accepte toute signature produite par une clé de ``PUBLIC_KEYS``.

Deux clés sont autorisées :

- ``dd676563a2dbf3d3``, clé historique : elle signe le manifeste ``update.json`` et le
  catalogue joint à la release, avec le secret ``AZIMUT_UPDATE_SIGNING_KEY`` de
  l'environnement ``release`` (approbation manuelle).
- ``2b2bf778c59ed71d`` (``CATALOG_SIGNING_KEY_ID``) : elle signe le catalogue de
  fraîcheur re-signé toutes les douze heures sur la branche ``update-catalog-data``,
  avec le secret ``AZIMUT_UPDATE_SIGNING_KEY`` de l'environnement ``release-catalog``
  (sans approbation manuelle, restreint à ``main``). Le workflow planifié sélectionne
  cette clé par ``CATALOG_SIGNING_KEY_ID``.

Rotation en deux temps (obligatoire) :
1. Publier une version qui ajoute la nouvelle clé publique ici tout en signant encore
   avec l'ancienne clé. Les clients installés l'acceptent et apprennent la nouvelle clé.
2. Changer le secret ``AZIMUT_UPDATE_SIGNING_KEY`` pour la nouvelle clé, passer
   ``--key-id`` du workflow à son identifiant, et définir éventuellement le secret
   ``AZIMUT_UPDATE_PREVIOUS_SIGNING_KEY`` (ancienne clé) le temps de l'adoption : le
   manifeste garde les champs historiques ``key_id``/``signature`` signés par l'ancienne
   clé et ajoute la nouvelle dans ``signatures``. Les clients ≤ 0.3.3, qui ignorent les
   champs inconnus, valident l'ancienne signature ; les nouveaux valident la nouvelle.
3. Politique de retrait :
   - **Hors compromission** : garder l'ancienne clé publique ici et la double signature
     tant que le retour arrière vers une release signée uniquement par l'ancienne clé
     reste proposé. Sans cette double signature, un client resté sur une version
     antérieure ne pourrait plus recevoir les releases suivantes, et une version
     antérieure ne serait plus vérifiable.
   - **En cas de compromission** : retirer immédiatement l'ancienne clé publique et
     l'ancien secret, repositionner ``MIN_ROLLBACK_VERSION`` ci-dessous sur la version
     de rotation : la liste des anciennes versions les exclut et ``check_older_version``
     refuse toute version sous ce plancher (``release_rollback_blocked``), avant même
     l'accès réseau. Leurs manifestes ne sont plus vérifiables.
Ne supprimez jamais une clé encore utilisée par une version installée ou par une release
encore proposée au retour arrière.
"""
from __future__ import annotations

# identifiant (16 premiers hexadécimaux du SHA-256 de la clé brute) → clé publique Ed25519 brute en base64.
# La clé privée associée n'est jamais dans le dépôt.
PUBLIC_KEYS: dict[str, str] = {
    # Clé historique : manifeste et catalogue des releases (environnement « release »).
    "dd676563a2dbf3d3": "mbFvptQWjLRQRjZiqAZ01Srv2XXKd6yE6OVCjT2Zry8=",
    # Clé du catalogue de fraîcheur re-signé toutes les douze heures (environnement
    # « release-catalog »).
    "2b2bf778c59ed71d": "ZbulZJqKjX8HkXvuAVDuy3KMDuGPbnWRHU2aLZzouBc=",
}

# Identifiant de la clé qui signe le catalogue de fraîcheur sur la branche
# ``update-catalog-data`` (secret de l'environnement ``release-catalog``). Elle figure
# dans ``PUBLIC_KEYS`` : les clients acceptent toute clé qui y est listée.
CATALOG_SIGNING_KEY_ID: str = "2b2bf778c59ed71d"

# Après une compromission de clé, version minimale encore proposée pour un retour
# arrière (incluse) ; None = toutes les versions plus anciennes que la version courante.
MIN_ROLLBACK_VERSION: str | None = None
