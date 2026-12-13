# Anthony38110 · Home Assistant Add-ons

Dépôt d'add-ons Home Assistant pré-compilés (`amd64`) et publiés automatiquement sur **GitHub Container Registry (GHCR)**.

## Installation dans Home Assistant

1. **Paramètres → Modules complémentaires → Boutique des modules complémentaires**
2. Menu `⋮` (en haut à droite) → **Dépôts**
3. Ajouter : `https://github.com/Anthony38110/ha-addons`

## Add-ons disponibles

| Add-on | Description | Accès |
| --- | --- | --- |
| `slicer_ad5x` | OrcaSlicer CLI headless & envoi 1-clic vers FlashForge AD5X | HA Ingress (`:8098`) |
| `grampsweb` | Serveur généalogique Gramps Web sobre (`2` workers, sans Redis/Celery) | Réseau interne (`:5000`) |
| `alexa_skill` | Passerelle Alexa Skill pour Music Assistant (sans port LAN exposé) | Réseau interne (`:5000`) |

> Toutes les données persistantes et secrets restent exclusivement stockés localement dans `/data` et les options Supervisor de votre instance Home Assistant.
