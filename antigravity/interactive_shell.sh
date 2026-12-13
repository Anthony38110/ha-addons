#!/usr/bin/env bash
# ==============================================================================
# SHELL INTERACTIF HA INGRESS (ttyd) — ANTIGRAVITY CLI (`agy`)
# ==============================================================================
# Lancé automatiquement lorsque l'administrateur ouvre le panneau « Antigravity » dans
# Home Assistant.
# - Force `SSH_CONNECTION` afin qu'`agy` utilise le flux officiel
#   « Remote SSH OAuth » (affichage d'une URL à ouvrir sur le navigateur du Mac
#   puis saisie du code d'autorisation), le conteneur n'ayant pas de navigateur.
# - Persiste les identifiants Google OAuth et préférences dans `/data/home/.gemini`.
# ==============================================================================
set -uo pipefail

export HOME="/data/home"
export PATH="/usr/local/bin:/data/home/.local/bin:${PATH}"
export LANG="C.UTF-8"
export LC_ALL="C.UTF-8"
export TERM="xterm-256color"
export SSH_CONNECTION="127.0.0.1 0 127.0.0.1 22"

CONFIG_DIR="/homeassistant"
[ -d "${CONFIG_DIR}" ] || CONFIG_DIR="/config"
cd "${CONFIG_DIR}" || cd "${HOME}"

clear || true
cat <<'EOF'
==============================================================================
  Antigravity IA · Terminal Admin Home Assistant (/homeassistant)
==============================================================================
  • Première connexion : sélectionne « Google OAuth », ouvre le lien affiché
    dans ton navigateur (Mac/téléphone), puis colle le code ici.
  • Session persistée dans /data/home/.gemini (survit aux redémarrages).
  • Tape `/model` dans agy pour choisir le modèle par défaut.
  • Tape `/exit` pour revenir au shell bash (/homeassistant).
==============================================================================
EOF

agy || true

echo ""
echo "Session agy fermée. Shell bash actif dans $(pwd) (tape 'agy' pour relancer)."
exec bash -l
