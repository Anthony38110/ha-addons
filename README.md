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
| `tuwunel` | Homeserver Matrix Rust léger (Sliding Sync natif, zéro fédération) | Réseau interne (`:8008`) |
| `antigravity` | Interface Web Chat Frosted Glass & terminal pour Antigravity CLI + pont Kaizen | HA Ingress admin (`:7681`) |
| `cave` | Gestion de cave à vin Climadiff (inventaire, scan IA, suivi climat) | HA Ingress (`:8097`) |
| `babyphone` | Portail Babyphone iPhone/Safari (PiP HLS + audio continu écran verrouillé) | HA Ingress (`:8098`) |
| `airband` | Réception VHF Airband AM (RTLSDR-Airband + Icecast interne) | HA Ingress (`:8099`) |
| `openwebrx` | Récepteur WebSDR multi-bandes OpenWebRX+ (`boot: manual`) | HA Ingress (`:8073`) |
| `reticulum` | Nœud Transport Reticulum (`rnsd`) & MeshChat LXMF (RNode LoRa) | HA Ingress (`:8099`) + TCP `4242` |

> Toutes les données persistantes et secrets restent exclusivement stockés localement dans `/data` et les options Supervisor de votre instance Home Assistant.
