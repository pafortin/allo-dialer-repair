#!/usr/bin/env python3
# allo_dialer_repair.py
# -*- coding: utf-8 -*-
"""Repare les entrees de file d'appel Allo qui n'affichent pas le nom du contact.

Version AUTONOME : un seul fichier, aucune dependance hors bibliotheque
standard Python (3.8+). Rien a installer.

CE QUI SE PASSE
---------------
Allo resout le nom affiche dans le power dialer AU MOMENT ou l'entree entre
dans la file, et ne le reevalue jamais. Si le numero est assigne a PLUSIEURS
fiches a cet instant, l'entree reste muette ("Poste et entreprise inconnus")
definitivement -- meme si on nettoie le CRM ensuite.

Deux fiches se retrouvent assignees au meme numero parce que :
  1. quand un numero inconnu appelle, Allo cree une fiche ANONYME qui recoit
     l'historique d'appels ;
  2. une source externe (CRM, import) pousse ensuite une fiche NOMMEE pour ce
     meme numero, avec le parametre `allow_duplicate_number` qui court-circuite
     le rapprochement.

PIEGE MAJEUR
------------
`POST /crm/people/search` avec `filters.phone_number` NE RENVOIE PAS les
fiches anonymes. Un numero peut donc sembler propre (1 resultat) tout en
etant assigne a 2 fiches. Le seul endroit ou Allo expose la liste complete
des assignations est le message du 409 NUMBER_ALREADY_ASSIGNED.

CE QUE FAIT CE SCRIPT
---------------------
Pour chaque entree JAMAIS APPELEE de la file :
  1. enumere toutes les assignations du numero (via le 409) ;
  2. si une seule, ne touche a rien ;
  3. sinon garde la fiche qui detient l'historique, y recopie le nom porte
     par les fiches redondantes, puis supprime ces dernieres ;
  4. supprime l'entree PAR POSITION et la reajoute -> le nom s'affiche.

Refuse d'agir (et laisse tout intact) si deux fiches detiennent un
historique -- l'API ne permet pas de les fusionner -- ou si une fiche a
supprimer est protegee.

Les entrees deja appelees ne sont jamais touchees.
Contrepartie : une entree reparee repart en fin de file.

AVERTISSEMENT
-------------
Meme en dry-run, l'enumeration des assignations cree une fiche "sonde" quand
le numero n'a aucune assignation, puis la supprime aussitot. Le dry-run
n'est donc pas totalement sans effet sur le CRM.

INSTALLATION
------------
Deposer ce fichier ou l'on veut, puis creer un .env a cote :

    ALLO_API_KEY=votre_cle_api_allo        # requis
    ALLO_BASE_URL=https://api.withallo.com # optionnel
    ALLO_NUMBER=+33XXXXXXXXX               # optionnel : votre ligne, jamais supprimee
    DEDUP_PROTECT_NAMES=Dupont,Martin      # optionnel : noms a ne jamais supprimer
    REPAIR_MAX=100                         # optionnel : plafond de reparations par run

Les variables d'environnement deja definies ont priorite sur le .env.

Usage :
    python3 allo_dialer_repair.py            # dry-run
    python3 allo_dialer_repair.py --apply    # applique
"""
import argparse
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).parent

# ── Config ────────────────────────────────────────────────────────────────────
_env_file = BASE_DIR / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        if "=" in _line and not _line.startswith("#"):
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

ALLO_API_KEY = os.environ.get("ALLO_API_KEY")
if not ALLO_API_KEY:
    raise SystemExit(
        "ALLO_API_KEY manquant. Renseignez-le dans un fichier .env place a cote "
        "de ce script, ou exportez-le dans l'environnement."
    )

ALLO_BASE_URL = os.environ.get("ALLO_BASE_URL", "https://api.withallo.com")
ALLO_NUMBER = os.environ.get("ALLO_NUMBER", "")
PROTECT_NAMES = {
    n.strip().lower()
    for n in os.environ.get("DEDUP_PROTECT_NAMES", "").split(",")
    if n.strip()
}
MAX_REPAIR = int(os.environ.get("REPAIR_MAX", "100"))

QUEUE_PATH = "/v2/api/dialing-queues/current"
NUMBERS_PATH = "/v2/api/dialing-queues/current/numbers"
PEOPLE_PATH = "/v2/api/crm/people"

LOG_FILE = BASE_DIR / "allo_dialer_repair.log"

_PER_ID = re.compile(r"per-[0-9A-Za-z]+")
# Nom de la sonde : reperable dans le CRM si un nettoyage echouait.
PROBE_NAME, PROBE_LAST = "__SONDE__", "ALLO-REPAIR"

# ── Logging ───────────────────────────────────────────────────────────────────
_handler = RotatingFileHandler(str(LOG_FILE), maxBytes=500_000, backupCount=3, encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log = logging.getLogger("allo_dialer_repair")
log.setLevel(logging.INFO)
log.addHandler(_handler)
log.addHandler(logging.StreamHandler())


# ── Allo API ──────────────────────────────────────────────────────────────────
def allo_request(method, path, body=None):
    """Appel HTTP Allo. Renvoie (status, corps_json). Ne leve jamais sur 4xx/5xx."""
    req = urllib.request.Request(
        f"{ALLO_BASE_URL}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Content-Type": "application/json",
            "Authorization": ALLO_API_KEY,
            "User-Agent": "allo-dialer-repair/1.0",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}


def delete_person(per_id):
    status, _ = allo_request("DELETE", f"{PEOPLE_PATH}/{per_id}")
    return 200 <= status < 300, status


# ── Numero canonique (E.164 FR) ───────────────────────────────────────────────
def canonicalize(raw):
    if not raw:
        return None
    plus = raw.strip().startswith("+")
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None
    if not plus:
        if digits.startswith("0") and len(digits) == 10:      # 06... -> +336...
            digits = "33" + digits[1:]
        # 33XXXXXXXXX -> +33XXXXXXXXX (deja sans +)
    return "+" + digits


def canon_numbers(fiche):
    out = []
    for n in (fiche.get("numbers") or []):
        c = canonicalize(n)
        if c:
            out.append(c)
    return out


def is_protected(f):
    """Fiche a ne jamais supprimer : safelist de noms, ou votre propre ligne."""
    if (f.get("last_name") or "").strip().lower() in PROTECT_NAMES:
        return True
    if (f.get("name") or "").strip().lower() in PROTECT_NAMES:
        return True
    if ALLO_NUMBER and canonicalize(ALLO_NUMBER) in canon_numbers(f):
        return True
    return False


# ── File d'appel ──────────────────────────────────────────────────────────────
def fetch_queue():
    """Pagine la file. Complete ou echoue."""
    entries, page = [], 1
    while True:
        status, body = allo_request("GET", f"{QUEUE_PATH}?page={page}&size=100")
        if status != 200:
            raise RuntimeError(
                f"lecture de la file incomplete : page {page} HTTP {status} "
                f"({len(entries)} entrees lues)"
            )
        entries.extend(body.get("data", []))
        if not body.get("pagination", {}).get("has_more"):
            break
        page += 1
    return entries


def pending_entries(entries):
    """Entrees jamais appelees. Les autres portent un historique a preserver."""
    return [e for e in entries if not e.get("call_id")]


def assigned_person_ids(number):
    """Toutes les fiches assignees au numero.

    Passe par le 409 NUMBER_ALREADY_ASSIGNED : c'est le seul endroit ou Allo
    les expose toutes. `filters.phone_number` masque les fiches anonymes.

    Effet de bord assume : si le numero n'a AUCUNE assignation, la sonde cree
    une fiche -- on la supprime immediatement et on renvoie [].
    """
    status, body = allo_request(
        "POST", PEOPLE_PATH,
        {"name": PROBE_NAME, "last_name": PROBE_LAST, "numbers": [number]},
    )
    if status == 409:
        message = (body.get("error") or {}).get("message", "")
        return _PER_ID.findall(message)
    if 200 <= status < 300:
        pid = (body.get("data") or {}).get("id") or body.get("id")
        if pid:
            log.info(f"  sonde : aucune assignation pour {number}, fiche {pid} supprimee")
            delete_person(pid)
        return []
    raise RuntimeError(f"enumeration des assignations impossible pour {number} : HTTP {status}")


def fetch_person(pid):
    status, body = allo_request("GET", f"{PEOPLE_PATH}/{pid}")
    if status != 200:
        raise RuntimeError(f"fiche {pid} illisible : HTTP {status}")
    return body.get("data") or {}


def _interactions(f):
    return int(f.get("interactions") or 0)


def plan_merge(people):
    """(keeper, updates, to_delete, raison).

    keeper vaut None quand il n'y a rien a faire, ou rien de sur a faire.
    On garde la fiche qui detient l'historique et on y recopie ce qui lui
    manque : l'historique est la seule chose irrecuperable.
    """
    if len(people) <= 1:
        return None, {}, [], "assignation deja unique"

    ordered = sorted(people, key=lambda f: (-_interactions(f), f.get("created_at") or ""))
    keeper, others = ordered[0], ordered[1:]

    with_history = [f for f in others if _interactions(f) > 0]
    if with_history:
        return None, {}, [], (
            f"irreparable : {len(with_history) + 1} fiches detiennent un historique, "
            f"l'API ne permet pas de les fusionner"
        )

    protected = [f for f in others if is_protected(f)]
    if protected:
        return None, {}, [], f"protege : fiche {protected[0]['id']} dans la safelist"

    updates = {}
    for field in ("name", "last_name", "job_title"):
        if keeper.get(field):
            continue
        for f in others:
            if f.get(field):
                updates[field] = f[field]
                break

    return keeper, updates, [f["id"] for f in others], "reparable"


def update_person(pid, updates):
    status, _ = allo_request("PUT", f"{PEOPLE_PATH}/{pid}", updates)
    return 200 <= status < 300


def delete_entry(position):
    """Supprime UNE entree, par position.

    Jamais par numero : ce filtre emporte toutes les entrees du numero, y
    compris celles deja appelees (verifie : removed=3).
    """
    status, _ = allo_request("DELETE", f"{NUMBERS_PATH}?position={position}")
    return 200 <= status < 300


def readd(number, fiche):
    item = {"number": number}
    for field in ("name", "last_name", "job_title"):
        if fiche.get(field):
            item[field] = fiche[field]
    company = fiche.get("company") or {}
    if isinstance(company, dict) and company.get("name"):
        item["company"] = company["name"]
    status, _ = allo_request("POST", NUMBERS_PATH, {"numbers": [item]})
    return 200 <= status < 300


def _label(f):
    return f"{f.get('name') or ''} {f.get('last_name') or ''}".strip() or "(anonyme)"


def repair(apply):
    mode = "APPLY (modifie CRM + file)" if apply else "DRY-RUN (aucune modification)"
    log.info(f"=== Reparation de la file — {mode} ===")

    entries = fetch_queue()
    pend = pending_entries(entries)
    log.info(f"{len(entries)} entrees, {len(pend)} en attente d'appel")

    stats = {"ok": 0, "deja_unique": 0, "irreparable": 0, "echec": 0}

    for e in pend:
        if stats["ok"] >= MAX_REPAIR:
            log.warning(f"Plafond {MAX_REPAIR} atteint, arret ce run")
            break

        number, position = e.get("number_to"), e.get("position")
        if not number or position is None:
            continue

        try:
            ids = assigned_person_ids(number)
            people = [fetch_person(pid) for pid in ids]
        except RuntimeError as exc:
            log.warning(f"  pos={position} {number} : {exc} — entree laissee intacte")
            stats["echec"] += 1
            continue

        keeper, updates, to_delete, reason = plan_merge(people)

        if keeper is None:
            if reason == "assignation deja unique":
                stats["deja_unique"] += 1
            else:
                stats["irreparable"] += 1
                log.info(f"  pos={position} {number} : {reason} — laissee intacte")
            continue

        merged = dict(keeper, **updates)

        if not apply:
            log.info(f"  [DRY] pos={position} {number} : {len(ids)} assignations -> "
                     f"garderait {keeper['id'][:18]}… ({_interactions(keeper)} interactions), "
                     f"y ecrirait {_label(merged)}, supprimerait {len(to_delete)} fiche(s), "
                     f"puis rejouerait l'entree")
            stats["ok"] += 1
            continue

        if updates and not update_person(keeper["id"], updates):
            log.warning(f"  pos={position} {number} : echec PUT sur {keeper['id']} — abandon")
            stats["echec"] += 1
            continue

        for pid in to_delete:
            good, code = delete_person(pid)
            if not good:
                log.warning(f"  echec DELETE fiche {pid} : HTTP {code}")
            time.sleep(0.25)

        if not delete_entry(position):
            log.warning(f"  pos={position} {number} : echec suppression de l'entree")
            stats["echec"] += 1
            continue

        if readd(number, merged):
            log.info(f"  REPARE pos={position} {number} -> {_label(merged)}")
            stats["ok"] += 1
        else:
            log.warning(f"  pos={position} {number} : entree supprimee mais reajout echoue")
            stats["echec"] += 1
        time.sleep(0.25)

    log.info(f"=== Termine — {stats} ===")
    if not apply:
        log.info("Rien n'a ete modifie. Relance avec --apply pour appliquer.")
    return stats


def main():
    ap = argparse.ArgumentParser(description="Repare les entrees de file Allo sans nom.")
    ap.add_argument("--apply", action="store_true", help="applique (defaut : dry-run)")
    repair(apply=ap.parse_args().apply)


if __name__ == "__main__":
    main()
