# allo-dialer-repair

Répare les entrées du power dialer [Allo](https://withallo.com) qui s'affichent sans nom — « Poste et entreprise inconnus » — alors que le contact existe bien dans le CRM.

Un seul fichier, uniquement la bibliothèque standard Python. Rien à installer.

## Le problème

Allo résout le nom affiché dans la file d'appel **au moment où l'entrée entre dans la file**, et ne le réévalue jamais ensuite. Si le numéro est assigné à **plusieurs fiches** à cet instant précis, l'entrée reste muette de façon définitive — même si vous nettoyez le CRM juste après.

Deux fiches se retrouvent assignées au même numéro parce que :

1. quand un numéro inconnu appelle, Allo crée une fiche **anonyme** qui reçoit l'historique d'appels ;
2. une source externe (CRM, import, synchronisation) pousse ensuite une fiche **nommée** pour ce même numéro, avec le paramètre `allow_duplicate_number` qui court-circuite le rapprochement.

Nettoyer le CRM ne suffit donc pas : l'entrée déjà dans la file garde son affichage vide. Il faut la retirer et la réinjecter.

## Le piège

`POST /crm/people/search` avec `filters.phone_number` **ne renvoie pas les fiches anonymes**.

Un numéro peut donc sembler parfaitement propre — un seul résultat — tout en étant assigné à deux fiches. Le seul endroit où Allo expose la liste complète des assignations est le message d'erreur du `409 NUMBER_ALREADY_ASSIGNED`.

Le script exploite ce comportement : il tente de créer une fiche « sonde » sur le numéro et lit les identifiants dans le message du 409.

## Ce que fait le script

Pour chaque entrée **jamais appelée** de la file :

1. énumère toutes les fiches assignées au numéro, via le 409 ;
2. s'il n'y en a qu'une, ne touche à rien ;
3. sinon, garde la fiche qui détient l'historique d'appels, y recopie le nom et le poste portés par les fiches redondantes, puis supprime ces dernières ;
4. supprime l'entrée **par position** et la réajoute — le nom s'affiche.

## Garanties

Le script refuse d'agir et laisse tout intact quand :

- **deux fiches détiennent un historique** d'appels — l'API Allo ne permet pas de les fusionner, et l'historique est la seule donnée irrécupérable ;
- **une fiche à supprimer est protégée**, par son nom (`DEDUP_PROTECT_NAMES`) ou parce qu'elle porte votre propre ligne (`ALLO_NUMBER`).

Par ailleurs :

- les entrées **déjà appelées ne sont jamais touchées** — elles portent un historique à préserver ;
- la suppression d'une entrée se fait **par position, jamais par numéro** : le filtre par numéro emporterait toutes les entrées de ce numéro, y compris celles déjà appelées ;
- le mode par défaut est le **dry-run**.

**Contrepartie à connaître :** une entrée réparée est retirée puis réajoutée, elle repart donc **en fin de file**.

## ⚠️ Le dry-run n'est pas totalement neutre

L'énumération des assignations passe par la création d'une fiche sonde. Quand le numéro n'a **aucune** assignation, cette fiche est réellement créée dans votre CRM — puis supprimée immédiatement par le script.

Elle porte le nom `__SONDE__ ALLO-REPAIR`, repérable dans le CRM si un nettoyage venait à échouer. C'est le seul effet de bord du dry-run.

## Installation

```bash
git clone https://github.com/pafortin/allo-dialer-repair.git
cd allo-dialer-repair
cp .env.example .env
# renseignez ALLO_API_KEY dans .env
```

Python 3.8 ou plus récent. Aucune dépendance.

## Configuration

Le script lit un fichier `.env` placé à côté de lui. Les variables déjà présentes dans l'environnement sont prioritaires.

| Variable | Requis | Défaut | Rôle |
|---|---|---|---|
| `ALLO_API_KEY` | **oui** | — | Clé API Allo |
| `ALLO_BASE_URL` | non | `https://api.withallo.com` | URL de base de l'API |
| `ALLO_NUMBER` | non | vide | Votre ligne. La fiche qui la porte n'est jamais supprimée. |
| `DEDUP_PROTECT_NAMES` | non | vide | Noms à ne jamais supprimer, séparés par des virgules. **Vide par défaut : sans valeur, aucune fiche n'est protégée par son nom.** |
| `REPAIR_MAX` | non | `100` | Plafond de réparations par exécution |

`.env` est dans `.gitignore`. Ne le versionnez jamais.

## Utilisation

```bash
python3 allo_dialer_repair.py            # dry-run : montre ce qui serait fait
python3 allo_dialer_repair.py --apply    # applique
```

Commencez toujours par un dry-run. Sortie type :

```
=== Reparation de la file — DRY-RUN (aucune modification) ===
128 entrees, 94 en attente d'appel
  [DRY] pos=42 +33600000001 : 2 assignations -> garderait per-XXXXXXXXXXXX…
        (3 interactions), y ecrirait Théo Durand, supprimerait 1 fiche(s),
        puis rejouerait l'entree
  pos=57 +33600000002 : irreparable : 2 fiches detiennent un historique,
        l'API ne permet pas de les fusionner — laissee intacte
=== Termine — {'ok': 1, 'deja_unique': 92, 'irreparable': 1, 'echec': 0} ===
```

Les statistiques finales se lisent ainsi :

| Clé | Sens |
|---|---|
| `ok` | entrées réparées (ou réparables, en dry-run) |
| `deja_unique` | numéro correctement assigné à une seule fiche — rien à faire |
| `irreparable` | conflit que l'API ne permet pas de résoudre sans perte |
| `echec` | erreur réseau ou HTTP ; l'entrée est laissée intacte |

Un journal complet est écrit dans `allo_dialer_repair.log`, en rotation à 500 Ko.

## Automatisation

### macOS — launchd

Créez `~/Library/LaunchAgents/allo-dialer-repair.plist` :

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>allo-dialer-repair</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>/chemin/vers/allo-dialer-repair/allo_dialer_repair.py</string>
        <string>--apply</string>
    </array>
    <key>StartInterval</key><integer>900</integer>
    <key>RunAtLoad</key><true/>
</dict>
</plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/allo-dialer-repair.plist  # activer
launchctl bootout   gui/$(id -u)/allo-dialer-repair                               # desactiver
```

Notez que `RunAtLoad` relance le job à chaque ouverture de session : pour une désactivation durable, retirez aussi le `.plist` du dossier.

### Linux — cron

```cron
*/15 * * * * cd /chemin/vers/allo-dialer-repair && /usr/bin/python3 allo_dialer_repair.py --apply
```

## Tests

```bash
python3 -m pytest tests/ -q
```

La suite est entièrement hors-ligne : la couche HTTP est mockée, aucun appel réseau n'est émis et aucun CRM réel n'est touché. Le script lui-même n'est jamais exécuté pour de vrai par les tests — c'est délibéré, à cause de la fiche sonde décrite plus haut.

## Limites connues

- **Deux fiches avec historique sont irréparables** par ce script. L'API Allo n'expose pas de fusion ; il faut trancher à la main dans l'interface.
- **Une entrée réparée repart en fin de file.** Sur une file longue et priorisée, l'ordre d'appel change.
- **Pas de retry sur 429.** En cas de limitation de débit, l'entrée est comptée en `echec` et laissée intacte ; la prochaine exécution la reprendra.
- **La canonicalisation des numéros est orientée France** (`06…` → `+336…`). Les autres formats sont conservés tels quels, préfixés de `+`.

## Avertissement

Ce projet n'est ni affilié à Allo, ni approuvé par Allo. Il s'appuie sur un comportement observé de leur API publique — notamment le contenu du message d'erreur 409 — qui peut changer sans préavis.

Le script **supprime des fiches CRM**. Faites un dry-run, lisez la sortie, et gardez une sauvegarde.

## Licence

MIT — voir [LICENSE](LICENSE).
