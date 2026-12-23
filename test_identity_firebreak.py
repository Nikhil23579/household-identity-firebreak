#!/usr/bin/env python3
"""Tests for identity_firebreak.py — stdlib unittest, no dependencies.

Run:  python3 -m unittest test_identity_firebreak -v
"""
import unittest

from identity_firebreak import (
    DAY, SchemaError, email_only_groups, generate_households,
    naive_transitive_groups, normalize_identity, resolve, run_benchmark,
    validate_fragment,
)

NOW = 1_800_000_000


def frag(fid, source, identities, attributes=None, ts=NOW - 90 * DAY):
    return {"fragment_id": fid, "source": source, "identities": identities,
            "attributes": attributes or {}, "timestamp": ts}


def household():
    """Ana + Ben: distinct CRM people sharing a tablet and household email."""
    return [
        frag("ana-crm", "crm",
             {"crm": "CRM-1", "loyalty": "LOY-1",
              "email": "ana@example.com", "phone": "+15550001111"},
             {"city": "Baltimore", "consent": "opt_in"}),
        frag("ben-crm", "crm",
             {"crm": "CRM-2", "loyalty": "LOY-2",
              "email": "ben@example.com", "phone": "+15550002222"},
             {"city": "Austin", "consent": "opt_out"}),
        frag("ana-tablet", "web",
             {"ECID": "ECID-tablet", "email": "ana@example.com"},
             {"city": "Oldtown"}, ts=NOW - DAY),
        frag("ben-tablet", "web",
             {"ECID": "ECID-tablet", "email": "ben@example.com"},
             {"city": "Oldtown"}, ts=NOW - DAY),
        frag("ana-household", "crm",
             {"crm": "CRM-1", "email": "family@example.com"}),
        frag("ben-household", "crm",
             {"crm": "CRM-2", "email": "family@example.com"}),
        frag("tablet-anon", "web", {"ECID": "ECID-tablet"}, ts=NOW - 3600),
        frag("orphan-1", "mobile", {"ECID": "ECID-nobody"}, ts=NOW - DAY),
    ]


class SchemaAndNormalizationTests(unittest.TestCase):
    def test_valid_fragment_passes_and_normalizes(self):
        rec = frag("f1", "crm", {"email": " Ana@Example.COM ",
                                 "phone": "+1 555-000-1111"})
        clean = validate_fragment(rec)
        self.assertEqual(clean["identities"]["email"], "ana@example.com")
        self.assertEqual(clean["identities"]["phone"], "+15550001111")

    def test_missing_field_rejected(self):
        with self.assertRaises(SchemaError):
            validate_fragment({"fragment_id": "f1"})

    def test_unknown_namespace_rejected(self):
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", "crm", {"ssn": "123"}))

    def test_invalid_email_and_phone_rejected(self):
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", "crm", {"email": "not-an-email"}))
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", "crm", {"phone": "call-me"}))

    def test_unknown_source_rejected(self):
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", "spreadsheet",
                                   {"email": "a@example.com"}))

    def test_empty_identities_rejected(self):
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", "crm", {}))

    def test_duplicate_fragment_id_rejected(self):
        dup = [frag("f1", "crm", {"crm": "CRM-1"}),
               frag("f1", "web", {"ECID": "E1"})]
        with self.assertRaises(SchemaError):
            resolve(dup)

    def test_normalize_identity(self):
        self.assertEqual(normalize_identity("email", " A@B.com "), "a@b.com")
        self.assertEqual(normalize_identity("phone", "+1 (555) 000-1111"),
                         "+15550001111")
        self.assertEqual(normalize_identity("crm", " CRM-1 "), "CRM-1")


class FirebreakTests(unittest.TestCase):
    def setUp(self):
        self.res = resolve(household())

    def test_household_members_stay_separate_people(self):
        people = [p for p in self.res.profiles if p.kind == "person"]
        self.assertEqual([p.profile_id for p in people], ["CRM-1", "CRM-2"])
        ana = self.res.profile_of("ana-crm")
        self.assertNotIn("ben-crm", ana.fragment_ids)
        self.assertEqual(ana.attributes["consent"], "opt_in")
        self.assertEqual(self.res.profile_of("ben-crm")
                         .attributes["consent"], "opt_out")

    def test_shared_tablet_ecid_detected_and_blocked(self):
        self.assertEqual(self.res.shared_devices, ["ECID-tablet"])
        reasons = {b.reason for b in self.res.blocked_merges}
        self.assertIn("shared_device", reasons)

    def test_household_email_is_contested_and_merges_nobody(self):
        contested = {(ns, v) for ns, v, _ in self.res.contested_identities}
        self.assertIn(("email", "family@example.com"), contested)
        reasons = {b.reason for b in self.res.blocked_merges}
        self.assertIn("contested_identity", reasons)

    def test_anonymous_tablet_fragment_quarantined_not_attributed(self):
        p = self.res.profile_of("tablet-anon")
        self.assertEqual(p.kind, "shared_device")
        self.assertEqual(p.fragment_ids, ["tablet-anon"])

    def test_signed_in_tablet_fragments_still_join_their_person(self):
        # The firebreak blocks the ECID bridge, not the person: Ana's own
        # tablet session joins Ana via her personal email.
        self.assertIn("ana-tablet", self.res.profile_of("ana-crm").fragment_ids)
        self.assertIn("ben-tablet", self.res.profile_of("ben-crm").fragment_ids)

    def test_orphan_stays_orphan(self):
        p = self.res.profile_of("orphan-1")
        self.assertEqual(p.kind, "orphan")
        self.assertEqual(p.fragment_ids, ["orphan-1"])

    def test_naive_baseline_collapses_the_household(self):
        groups = naive_transitive_groups(household())
        collapsed = next(g for g in groups if "ana-crm" in g)
        self.assertIn("ben-crm", collapsed)  # the bug this project prevents

    def test_email_only_baseline_also_collapses_on_household_email(self):
        groups = email_only_groups(household())
        collapsed = next(g for g in groups if "ana-household" in g)
        self.assertIn("ben-household", collapsed)

    def test_transitive_chain_blocked_at_collision(self):
        # A -phone- web -email- B: no single identity is contested, but the
        # chain would still join two CRM ids, so the second hop is blocked.
        frags = [
            frag("a-crm", "crm", {"crm": "CRM-1", "phone": "+15550001111"}),
            frag("bridge", "web", {"phone": "+15550001111",
                                   "email": "b@example.com"}),
            frag("b-crm", "crm", {"crm": "CRM-2", "email": "b@example.com"}),
        ]
        res = resolve(frags)
        self.assertNotEqual(res.profile_of("a-crm").profile_id,
                            res.profile_of("b-crm").profile_id)
        self.assertTrue(any(b.reason == "distinct_strong_ids"
                            for b in res.blocked_merges))

    def test_personal_ecid_merges_anonymous_into_one_person(self):
        frags = [
            frag("crm", "crm", {"crm": "CRM-1", "email": "a@example.com"}),
            frag("web", "web", {"ECID": "E1", "email": "a@example.com"}),
            frag("anon", "web", {"ECID": "E1"}),
        ]
        res = resolve(frags)
        self.assertEqual(len(res.profiles), 1)
        self.assertEqual(res.shared_devices, [])

    def test_anonymous_fragments_merge_with_each_other(self):
        frags = [
            frag("web", "web", {"ECID": "E1", "email": "a@example.com"}),
            frag("mobile", "mobile", {"ECID": "E1", "phone": "+15550001111"}),
        ]
        res = resolve(frags)
        self.assertEqual(len(res.profiles), 1)
        self.assertEqual(res.profiles[0].kind, "anonymous")

    def test_contested_only_fragment_is_quarantined_as_orphan(self):
        frags = household() + [
            frag("pos", "pos", {"email": "family@example.com"}),
        ]
        res = resolve(frags)
        # The POS fragment carries only the contested household email: it
        # must not be credited to Ana or Ben arbitrarily.
        self.assertEqual(res.profile_of("pos").fragment_ids, ["pos"])

    def test_two_loyalty_ids_also_collide(self):
        frags = [
            frag("a", "loyalty", {"loyalty": "LOY-1", "email": "x@example.com"}),
            frag("b", "loyalty", {"loyalty": "LOY-2", "email": "x@example.com"}),
        ]
        res = resolve(frags)
        self.assertEqual(len([p for p in res.profiles
                              if p.kind == "person"]), 2)

    def test_resolution_is_deterministic_under_shuffle(self):
        a = resolve(household())
        b = resolve(list(reversed(household())))
        self.assertEqual(
            [(p.profile_id, p.fragment_ids, p.attributes) for p in a.profiles],
            [(p.profile_id, p.fragment_ids, p.attributes) for p in b.profiles])
        self.assertEqual(len(a.blocked_merges), len(b.blocked_merges))


class MergePolicyAndExplainTests(unittest.TestCase):
    def test_crm_attribute_beats_newer_web(self):
        res = resolve(household())
        self.assertEqual(res.profile_of("ana-crm").attributes["city"],
                         "Baltimore")

    def test_attribute_conflict_recorded_with_winner_and_losers(self):
        res = resolve(household())
        conflicts = res.profile_of("ana-crm").attribute_conflicts
        city = next(c for c in conflicts if c["attribute"] == "city")
        self.assertEqual(city["winner_value"], "Baltimore")
        self.assertIn("Oldtown", city["losing_values"].values())

    def test_explain_merge_returns_identity_path(self):
        frags = [
            frag("crm", "crm", {"crm": "CRM-1", "email": "a@example.com"}),
            frag("web", "web", {"ECID": "E1", "email": "a@example.com"}),
            frag("mobile", "mobile", {"ECID": "E1", "phone": "+15550001111"}),
        ]
        res = resolve(frags)
        path = res.explain_merge("crm", "mobile")
        self.assertEqual([step[1] for step in path], ["email", "ECID"])

    def test_explain_merge_none_when_not_merged(self):
        res = resolve(household())
        self.assertIsNone(res.explain_merge("ana-crm", "ben-crm"))
        self.assertEqual(res.explain_merge("ana-crm", "ana-crm"), [])

    def test_explain_not_merged_names_the_block(self):
        res = resolve(household())
        why = res.explain_not_merged("ana-crm", "ben-crm")
        self.assertIn("blocked", why)
        self.assertIn("CRM-1", why)
        self.assertIn("CRM-2", why)

    def test_explain_unknown_fragment_raises(self):
        res = resolve(household())
        with self.assertRaises(KeyError):
            res.explain_merge("ana-crm", "nope")


class BenchmarkTests(unittest.TestCase):
    def test_benchmark_zero_false_merges(self):
        result = run_benchmark(seed=42, n_households=100)
        fb, nv, em = (result["firebreak"], result["naive_transitive"],
                      result["email_only"])
        self.assertEqual(fb["false_merge_profiles"], 0)
        self.assertEqual(fb["people_collapsed"], 0)
        self.assertGreater(nv["false_merge_profiles"], 0)
        self.assertGreater(em["false_merge_profiles"], 0)
        self.assertEqual(fb["fragment_assignment_recall"], 1.0)
        self.assertLess(em["fragment_assignment_recall"], 1.0)
        self.assertEqual(result["profile_kinds"]["person"],
                         result["true_people"])
        self.assertGreater(result["blocked_merges"], 0)
        self.assertGreater(result["shared_devices_detected"], 0)

    def test_benchmark_holds_on_another_seed(self):
        result = run_benchmark(seed=7, n_households=250)
        self.assertEqual(result["firebreak"]["false_merge_profiles"], 0)
        self.assertEqual(result["firebreak"]["people_collapsed"], 0)
        self.assertGreater(result["naive_transitive"]["people_collapsed"], 0)

    def test_synthetic_households_are_seeded_and_reproducible(self):
        a = generate_households(seed=7, n_households=20)
        b = generate_households(seed=7, n_households=20)
        self.assertEqual(a[0], b[0])
        self.assertEqual(a[1], b[1])


if __name__ == "__main__":
    unittest.main()
