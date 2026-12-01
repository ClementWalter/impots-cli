# impots-cli

**Visibility: public.**

Also a Claude Desktop extension: download `impots-cli.mcpb` from the
[latest release](https://github.com/ClementWalter/impots-cli/releases/latest)
or from <https://clementwalter.github.io/claude-extensions/>. In Claude, ask to
connect your impots.gouv.fr account: a Chrome window opens on the login page,
sign in there.

Ton **espace particulier impots.gouv.fr** depuis le terminal :

- lister et télécharger **tous les documents** (avis d'impôt, déclarations, taxes
  foncières et d'habitation, relances…) de toutes les années, en PDF ;
- lire la **messagerie sécurisée** : fils de discussion, pièces jointes, accusés de
  réception ;
- **écrire** une nouvelle demande avec pièces jointes (simulation sans `--yes`).

Il n'existe pas d'API officielle pour les particuliers : l'« API Impôt particulier »
de la DGFiP est réservée aux administrations habilitées.

## Pourquoi ça passe par Chrome

Le login (`cfspart-idp.impots.gouv.fr`) est derrière un bot manager Radware, qui
répond par un challenge JavaScript à tout client HTTP qui n'est pas un navigateur.
La messagerie est en plus une application JSF/PrimeFaces à état. La CLI pilote donc
un **Chrome dédié** via le DevTools Protocol : les PDF sont récupérés par `fetch`
dans un onglet connecté, et la messagerie est pilotée par son vrai DOM.

Le Chrome dédié (profil `~/.impots-chrome`, port 9224) démarre tout seul. Il garde
les cookies et l'appareil de confiance d'un lancement à l'autre.

Sur une machine sans écran (un serveur Linux), ce Chrome tourne en headless et
personne ne peut s'y connecter. La session vient alors du Mac : `impots login`
y enregistre les cookies de session DGFiP dans `~/.config/impots-cli/config.json`
et, via le coffre (`claudine-secret`), les rend disponibles aux autres machines,
qui les injectent dans Chrome avant d'ouvrir le site. `impots auth-sync` relance
la synchronisation, `impots auth-status` dit où est la session.

## Installation

```bash
git clone https://github.com/ClementWalter/impots-cli ~/Documents/impots-cli
uv run ~/Documents/claudine/scripts/link_clis.py   # met `impots` sur le PATH
impots connect                                      # ouvre la fenêtre ; connecte-toi dedans
```

Il faut [uv](https://docs.astral.sh/uv/) et Google Chrome.

## Utilisation

```bash
impots whoami
impots documents --year 2026
impots download --all                    # ~/Downloads/impots/<année>/<Libellé>.pdf, idempotent
impots messages
impots message 1234567890 --save
impots topics
impots send --topic 14 --body-file demande.txt --attach piece.pdf         # simulation
impots send --topic 14 --body-file demande.txt --attach piece.pdf --yes   # envoi réel
```

Voir [SKILL.md](SKILL.md) pour le détail des commandes et les pièges connus.

## Tests

```bash
uv run --script tests/test_impots_cli.py
```

Tests hors ligne, sur du HTML synthétique qui reproduit la structure des vraies pages.

## Privacy Policy

See https://clementwalter.github.io/claude-extensions/privacy/. The tool talks
only to impots.gouv.fr, from a Chrome window on your machine, and writes only the
files you ask it to download. It never stores your password.
