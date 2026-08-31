# tests/test_allo_dialer_repair.py
"""Suite hors-ligne : aucun appel reseau, aucun effet sur un CRM reel.

Le script n'est jamais execute pour de vrai ici. C'est deliberé : meme en
dry-run, `assigned_person_ids()` cree une fiche sonde dans le CRM. Tout
passe donc par des mocks de la couche HTTP.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

# Le module exige une cle au chargement : on en fournit une factice.
os.environ.setdefault("ALLO_API_KEY", "cle-de-test-non-valide")

import allo_dialer_repair as rep

PEOPLE = "/v2/api/crm/people"
NUMBERS = "/v2/api/dialing-queues/current/numbers"


def person(pid, num, name=None, last=None, inter=0, job=None, company=None):
    return {"id": pid, "name": name, "last_name": last, "job_title": job,
            "numbers": [num], "interactions": inter, "emails": [],
            "company": company, "created_at": "2026-06-01"}


def entry(pos, num, called=False):
    e = {"position": pos, "number_to": num}
    if called:
        e["call_id"] = f"cll-{pos}"
    return e


def conflict(ids):
    msg = "One or more phone numbers are already assigned to existing people: " + ", ".join(ids) + "."
    return (409, {"error": {"code": "NUMBER_ALREADY_ASSIGNED", "message": msg}})


def wire(calls, queue, ids, people):
    """Faux backend Allo : enregistre les appels et repond de facon plausible."""
    def fake(method, path, body=None):
        calls.append((method, path, body))
        if path.startswith("/v2/api/dialing-queues/current?"):
            return (200, {"data": queue, "pagination": {"has_more": False}})
        if method == "POST" and path == PEOPLE:
            return conflict(ids)
        if method == "GET" and path.startswith(PEOPLE + "/"):
            return (200, {"data": people[path.rsplit("/", 1)[1]]})
        return (200, {"data": {"removed": 1}})
    return fake


def scenario():
    queue = [entry(42, "+33600000001")]
    ids = ["per-GHOST", "per-NAMED"]
    people = {"per-GHOST": person("per-GHOST", "+33600000001", inter=3),
              "per-NAMED": person("per-NAMED", "+33600000001", "Théo", "Durand")}
    return queue, ids, people


class TestAssignedPersonIds(unittest.TestCase):
    """Le 409 est le SEUL endroit ou Allo expose toutes les assignations :
    /crm/people/search masque les fiches anonymes."""

    def test_parses_ids_from_conflict(self):
        with patch.object(rep, "allo_request", return_value=conflict(["per-AAA", "per-BBB"])):
            self.assertEqual(rep.assigned_person_ids("+33600000001"), ["per-AAA", "per-BBB"])

    def test_created_probe_is_deleted_and_reported_empty(self):
        """Zero assignation : la sonde cree une fiche -> la supprimer aussitot."""
        with patch.object(rep, "allo_request", return_value=(201, {"data": {"id": "per-SONDE"}})), \
             patch.object(rep, "delete_person", return_value=(True, 200)) as dp:
            ids = rep.assigned_person_ids("+33600000001")
        self.assertEqual(ids, [])
        dp.assert_called_once_with("per-SONDE")

    def test_raises_on_unexpected_status(self):
        with patch.object(rep, "allo_request", return_value=(500, {})):
            with self.assertRaises(RuntimeError):
                rep.assigned_person_ids("+33600000001")


class TestPlanMerge(unittest.TestCase):
    def test_nothing_to_do_when_single_assignment(self):
        keeper, _, _, reason = rep.plan_merge([person("per-A", "+33600000001", "Jean", "Dupont")])
        self.assertIsNone(keeper)
        self.assertIn("unique", reason)

    def test_keeps_history_holder_and_copies_name_onto_it(self):
        """Fantome anonyme avec historique + fiche nommee sans historique."""
        ghost = person("per-GHOST", "+33600000001", inter=3)
        named = person("per-NAMED", "+33600000001", "Théo", "Durand",
                       job="Conducteur", company={"name": "ACME"})
        keeper, updates, to_delete, _ = rep.plan_merge([ghost, named])
        self.assertEqual(keeper["id"], "per-GHOST", "on garde la fiche qui detient l'historique")
        self.assertEqual(updates["name"], "Théo")
        self.assertEqual(updates["last_name"], "Durand")
        self.assertEqual(updates["job_title"], "Conducteur")
        self.assertEqual(to_delete, ["per-NAMED"])

    def test_no_update_when_keeper_already_named(self):
        keeper = person("per-K", "+33600000001", "Jean", "Dupont", inter=5)
        dup = person("per-D", "+33600000001", "Jean", "Dupont")
        k, updates, to_delete, _ = rep.plan_merge([keeper, dup])
        self.assertEqual(k["id"], "per-K")
        self.assertEqual(updates, {})
        self.assertEqual(to_delete, ["per-D"])

    def test_refuses_when_two_fiches_hold_history(self):
        """Fusionner deux historiques est impossible via l'API : ne rien casser."""
        a = person("per-A", "+33600000001", "Jean", "Dupont", inter=3)
        b = person("per-B", "+33600000001", "Jean", "Dupont", inter=5)
        keeper, _, to_delete, reason = rep.plan_merge([a, b])
        self.assertIsNone(keeper)
        self.assertEqual(to_delete, [])
        self.assertIn("historique", reason.lower())

    def test_refuses_to_delete_protected_fiche(self):
        ghost = person("per-GHOST", "+33600000001", inter=3)
        prot = person("per-PROT", "+33600000001", "Jean", "Dupont")
        with patch.object(rep, "is_protected", side_effect=lambda f: f["id"] == "per-PROT"):
            keeper, _, _, reason = rep.plan_merge([ghost, prot])
        self.assertIsNone(keeper)
        self.assertIn("protege", reason.lower())


class TestRepair(unittest.TestCase):
    def test_full_repair_sequence(self):
        queue, ids, people = scenario()
        calls = []
        with patch.object(rep, "allo_request", side_effect=wire(calls, queue, ids, people)), \
             patch.object(rep, "delete_person", return_value=(True, 200)) as dp, \
             patch.object(rep.time, "sleep"):
            stats = rep.repair(apply=True)

        self.assertEqual(stats["ok"], 1)
        dp.assert_called_once_with("per-NAMED")
        puts = [(p, b) for m, p, b in calls if m == "PUT"]
        self.assertEqual(puts[0][0], f"{PEOPLE}/per-GHOST")
        self.assertEqual(puts[0][1]["name"], "Théo")
        deletes = [p for m, p, _ in calls if m == "DELETE"]
        self.assertTrue(any("position=42" in p for p in deletes))
        self.assertFalse(any("number=" in p for p in deletes),
                         "supprimer par numero emporterait les entrees deja appelees")
        adds = [b for m, p, b in calls if m == "POST" and p == NUMBERS]
        self.assertEqual(len(adds), 1)

    def test_dry_run_writes_nothing(self):
        queue, ids, people = scenario()
        calls = []
        with patch.object(rep, "allo_request", side_effect=wire(calls, queue, ids, people)), \
             patch.object(rep, "delete_person") as dp, \
             patch.object(rep.time, "sleep"):
            rep.repair(apply=False)

        self.assertFalse(dp.called)
        self.assertEqual([m for m, p, b in calls if m in ("PUT", "DELETE")], [])
        self.assertEqual([p for m, p, b in calls if m == "POST" and p == NUMBERS], [])

    def test_called_entries_untouched(self):
        queue = [entry(7, "+33600000001", called=True)]
        ids = ["per-GHOST", "per-NAMED"]
        people = {"per-GHOST": person("per-GHOST", "+33600000001", inter=3),
                  "per-NAMED": person("per-NAMED", "+33600000001", "Théo", "D")}
        calls = []
        with patch.object(rep, "allo_request", side_effect=wire(calls, queue, ids, people)), \
             patch.object(rep, "delete_person") as dp, \
             patch.object(rep.time, "sleep"):
            rep.repair(apply=True)
        self.assertFalse(dp.called)
        self.assertEqual([m for m, p, b in calls if m == "DELETE"], [])

    def test_pending_entries_excludes_called(self):
        entries = [entry(1, "+33600000001", called=True), entry(2, "+33600000002")]
        self.assertEqual([e["position"] for e in rep.pending_entries(entries)], [2])

    def test_queue_pagination_is_complete_or_fails(self):
        """Une page en erreur doit faire echouer la lecture, pas la tronquer."""
        def flaky(method, path, body=None):
            if "page=1" in path:
                return (200, {"data": [entry(1, "+33600000001")], "pagination": {"has_more": True}})
            return (500, {})
        with patch.object(rep, "allo_request", side_effect=flaky):
            with self.assertRaises(RuntimeError):
                rep.fetch_queue()

    def test_repair_cap_is_enforced(self):
        queue = [entry(i, f"+3360000000{i}") for i in range(1, 4)]
        ids = ["per-GHOST", "per-NAMED"]
        people = {"per-GHOST": person("per-GHOST", "+33600000001", inter=3),
                  "per-NAMED": person("per-NAMED", "+33600000001", "Théo", "D")}
        calls = []
        with patch.object(rep, "allo_request", side_effect=wire(calls, queue, ids, people)), \
             patch.object(rep, "delete_person", return_value=(True, 200)), \
             patch.object(rep.time, "sleep"), \
             patch.object(rep, "MAX_REPAIR", 2):
            stats = rep.repair(apply=True)
        self.assertEqual(stats["ok"], 2)


class TestPhoneHelpers(unittest.TestCase):
    def test_canonicalize(self):
        cases = {
            "0612345678": "+33612345678",
            "+33612345678": "+33612345678",
            "33612345678": "+33612345678",
            "06 12 34 56 78": "+33612345678",
            "+33 6 12 34 56 78": "+33612345678",
            "": None,
            None: None,
            "abc": None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(rep.canonicalize(raw), expected)

    def test_canon_numbers_skips_empty(self):
        fiche = {"numbers": ["0612345678", "", "+33777777777", None]}
        self.assertEqual(rep.canon_numbers(fiche), ["+33612345678", "+33777777777"])

    def test_is_protected_by_name_and_by_own_line(self):
        with patch.object(rep, "PROTECT_NAMES", {"dupont"}), \
             patch.object(rep, "ALLO_NUMBER", "+33699999999"):
            self.assertTrue(rep.is_protected(person("per-1", "+33600000001", "Jean", "Dupont")))
            self.assertTrue(rep.is_protected(person("per-2", "+33699999999")))
            self.assertFalse(rep.is_protected(person("per-3", "+33600000001", "Jean", "Martin")))

    def test_no_protection_by_default(self):
        """Defaut vide : rien n'est protege tant que rien n'est configure."""
        self.assertEqual(rep.PROTECT_NAMES, set())


class TestNoSecretsShipped(unittest.TestCase):
    def test_credential_comes_from_environment(self):
        source = (Path(__file__).parent.parent / "allo_dialer_repair.py").read_text()
        self.assertIn('os.environ.get("ALLO_API_KEY")', source)

    def test_no_env_file_committed(self):
        self.assertFalse((Path(__file__).parent.parent / ".env").exists(),
                         ".env ne doit jamais etre versionne")

    def test_stdlib_only(self):
        source = (Path(__file__).parent.parent / "allo_dialer_repair.py").read_text()
        third_party = [l for l in source.splitlines()
                       if l.startswith(("import ", "from "))
                       and not any(m in l for m in (
                           "argparse", "json", "logging", "os", "re", "time",
                           "urllib", "pathlib"))]
        self.assertEqual(third_party, [], "le script doit rester sans dependance")


if __name__ == "__main__":
    unittest.main()
