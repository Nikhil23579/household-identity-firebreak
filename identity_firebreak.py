#!/usr/bin/env python3
"""household-identity-firebreak — stopping shared household identities from
collapsing distinct people into one profile.

This is NOT Adobe software and makes no Adobe API calls. It is a small,
stdlib-only local model of one specific identity-resolution failure mode
that Adobe Experience Platform / Real-Time CDP consultants have to design
against:

    A family shares a tablet (one ECID), a household email, and a landline
    phone. Plain transitive identity-graph merging treats every shared
    identity as proof of "same person", so the tablet bridges two distinct
    CRM customers and they collapse into a single profile — one person's
    consent, attributes, and journey state now contaminate the other's.

The firebreak implemented here:

  * Identity namespaces have trust tiers. CRM id and loyalty id are strong
    (person-level); email and phone are medium (usually a person, sometimes
    a household); ECID is weak (a device/browser, routinely shared).
  * A merge that would join two components already holding *distinct*
    strong ids is blocked and recorded as a conflict, never silently made.
  * An identity value claimed directly by two distinct CRM/loyalty ids
    (e.g. the household email on both spouses' CRM records) is contested:
    it is not used to merge anyone, and fragments carrying only contested
    identities are quarantined instead of being attributed arbitrarily.
  * An ECID that touches two distinct resolved people is a shared device:
    its fragments stay in a quarantined shared-device cluster rather than
    being credited to whichever person happened to merge first.
  * Fragments sharing no identity with anyone stay orphans. Nothing is
    force-merged to make the profile count look tidy.
  * Every accepted merge is explainable as a path of shared identities,
    and every blocked merge carries the reason it was blocked.

All data is synthetic and seeded. No employer data, no real customer data.

Run:
    python3 identity_firebreak.py --demo        # small readable walkthrough
    python3 identity_firebreak.py --benchmark   # seeded benchmark vs baselines
    python3 identity_firebreak.py --file sample_fragments.json
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Fragment schema + identity namespaces / trust tiers
# ---------------------------------------------------------------------------

# Trust tiers are the whole point of this project. A shared ECID is evidence
# of a shared *device*, not a shared person; a shared CRM id is a person.
STRONG_NAMESPACES = ("crm", "loyalty")        # person-level, unique by design
MEDIUM_NAMESPACES = ("email", "phone")        # usually a person, sometimes a household
WEAK_NAMESPACES = ("ECID",)                   # device/browser, routinely shared
IDENTITY_NAMESPACES = set(STRONG_NAMESPACES + MEDIUM_NAMESPACES + WEAK_NAMESPACES)
# Edges are considered strongest-first so a weak identity can never be the
# bridge that forms before the strong identities have had their say.
NAMESPACE_ORDER = {"crm": 0, "loyalty": 1, "email": 2, "phone": 3, "ECID": 4}

SOURCES = {"crm", "loyalty", "web", "mobile", "call_center", "pos"}
# Merge-policy precedence for attributes: CRM beats a newer web value, etc.
SOURCE_PRIORITY = {"crm": 5, "loyalty": 4, "call_center": 3, "pos": 2,
                   "mobile": 1, "web": 0}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")


class SchemaError(ValueError):
    """Raised when a fragment does not match the expected schema."""


def normalize_identity(namespace: str, value: str) -> str:
    """Canonical form so ' Ana@Example.com ' and 'ana@example.com' match,
    and '+1 555-000-1111' matches '+15550001111'. Without this step the
    graph under-merges on formatting, which is a different bug than the
    over-merging this project targets — both have to be handled."""
    value = value.strip()
    if namespace == "email":
        return value.lower()
    if namespace == "phone":
        return value.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    return value


def validate_fragment(rec) -> dict:
    """Validate one profile fragment. Returns a clean, normalized copy."""
    if not isinstance(rec, dict):
        raise SchemaError("fragment must be an object")
    for required in ("fragment_id", "source", "identities", "attributes", "timestamp"):
        if required not in rec:
            raise SchemaError(f"fragment missing required field: {required}")
    if not isinstance(rec["fragment_id"], str) or not rec["fragment_id"].strip():
        raise SchemaError("fragment_id must be a non-empty string")
    if rec["source"] not in SOURCES:
        raise SchemaError(f"unknown source: {rec['source']!r}")
    if not isinstance(rec["attributes"], dict):
        raise SchemaError("attributes must be an object")
    if not isinstance(rec["timestamp"], (int, float)):
        raise SchemaError("timestamp must be a number (epoch seconds)")
    identities = rec["identities"]
    if not isinstance(identities, dict) or not identities:
        raise SchemaError("identities must be a non-empty object")
    clean = {}
    for ns, value in identities.items():
        if ns not in IDENTITY_NAMESPACES:
            raise SchemaError(f"unknown identity namespace: {ns!r}")
        if not isinstance(value, str) or not value.strip():
            raise SchemaError(f"identity {ns} must be a non-empty string")
        value = normalize_identity(ns, value)
        if ns == "email" and not _EMAIL_RE.match(value):
            raise SchemaError(f"invalid email identity: {value!r}")
        if ns == "phone" and not _PHONE_RE.match(value):
            raise SchemaError(f"invalid phone identity: {value!r}")
        clean[ns] = value
    out = dict(rec)
    out["identities"] = clean
    out["attributes"] = dict(rec["attributes"])
    return out


# ---------------------------------------------------------------------------
# Union-find with a guard: the firebreak itself
# ---------------------------------------------------------------------------

class _UnionFind:
    def __init__(self, items):
        self.parent = {x: x for x in items}

    def find(self, x):
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return ra
        lo, hi = sorted([ra, rb])  # deterministic root choice
        self.parent[hi] = lo
        return lo


@dataclass
class BlockedMerge:
    """A merge the firebreak refused, with the reason. These are the audit
    trail a consultant shows when someone asks 'why are these two profiles
    still separate?' — or, in the naive system, why they wrongly are not."""
    fragment_a: str
    fragment_b: str
    namespace: str
    value: str
    reason: str          # distinct_strong_ids | contested_identity | shared_device
    strong_ids: list     # the distinct CRM/loyalty ids that would have collided


@dataclass
class ResolvedProfile:
    profile_id: str
    kind: str            # person | anonymous | shared_device | orphan
    identities: dict     # namespace -> sorted list of values seen
    attributes: dict
    fragment_ids: list
    attribute_conflicts: list = field(default_factory=list)

    @property
    def strong_ids(self) -> dict:
        return {ns: self.identities[ns] for ns in STRONG_NAMESPACES
                if ns in self.identities}


@dataclass
class Resolution:
    profiles: list                 # list[ResolvedProfile], sorted by profile_id
    blocked_merges: list           # list[BlockedMerge]
    contested_identities: list     # [(namespace, value, [strong ids])]
    shared_devices: list           # [ECID values touching >=2 people]
    _accepted_edges: list = field(default_factory=list, repr=False)
    _fragment_ids: set = field(default_factory=set, repr=False)

    def profile_of(self, fragment_id: str):
        for p in self.profiles:
            if fragment_id in p.fragment_ids:
                return p
        return None

    def explain_merge(self, fragment_a: str, fragment_b: str):
        """Path of shared identities linking two fragments, e.g.
        [('crm-1', 'email', 'ana@example.com', 'web-1'), ...].
        Returns [] if same fragment, None if they are not merged."""
        for fid in (fragment_a, fragment_b):
            if fid not in self._fragment_ids:
                raise KeyError(f"unknown fragment: {fid!r}")
        if fragment_a == fragment_b:
            return []
        adjacency = defaultdict(list)
        for a, ns, value, b in self._accepted_edges:
            adjacency[a].append((b, ns, value))
            adjacency[b].append((a, ns, value))
        # BFS for the shortest, most legible explanation.
        queue = deque([fragment_a])
        came_from = {fragment_a: None}
        while queue:
            node = queue.popleft()
            if node == fragment_b:
                break
            for nxt, ns, value in sorted(adjacency[node]):
                if nxt not in came_from:
                    came_from[nxt] = (node, ns, value)
                    queue.append(nxt)
        if fragment_b not in came_from:
            return None
        path, node = [], fragment_b
        while came_from[node] is not None:
            prev, ns, value = came_from[node]
            path.append((prev, ns, value, node))
            node = prev
        return list(reversed(path))

    def explain_not_merged(self, fragment_a: str, fragment_b: str) -> str:
        """Human-readable answer to 'why aren't these the same profile?'"""
        path = self.explain_merge(fragment_a, fragment_b)
        if path is not None:
            steps = "; ".join(f"{a} -[{ns}={v}]-> {b}" for a, ns, v, b in path)
            return f"merged via: {steps}" if steps else "same fragment"
        pa, pb = self.profile_of(fragment_a), self.profile_of(fragment_b)
        for blocked in self.blocked_merges:
            # A blocked edge anywhere between the two profiles explains it,
            # even if the two fragments asked about were not its endpoints.
            if (blocked.fragment_a in pa.fragment_ids
                    and blocked.fragment_b in pb.fragment_ids) or \
               (blocked.fragment_b in pa.fragment_ids
                    and blocked.fragment_a in pb.fragment_ids):
                return (f"merge blocked ({blocked.reason}): shared "
                        f"{blocked.namespace}={blocked.value} would have "
                        f"joined distinct strong ids {blocked.strong_ids}")
        return ("no shared identity path: the fragments share no identity, "
                "directly or transitively, so they stay separate")


def _strong_ids_of(fragments) -> dict:
    """namespace -> set of values, for strong namespaces only."""
    out = defaultdict(set)
    for frag in fragments:
        for ns in STRONG_NAMESPACES:
            if ns in frag["identities"]:
                out[ns].add(frag["identities"][ns])
    return dict(out)


def _would_collide(ids_a: dict, ids_b: dict):
    """Distinct strong ids that a union would force into one profile, or
    None if the union is safe. A person legitimately holds one CRM id and
    one loyalty id; two CRM ids (or two loyalty ids) means two people."""
    collisions = []
    for ns in STRONG_NAMESPACES:
        merged = ids_a.get(ns, set()) | ids_b.get(ns, set())
        if len(merged) > 1:
            collisions.extend(f"{ns}={v}" for v in sorted(merged))
    return collisions or None


def resolve(fragments) -> Resolution:
    """Resolve fragments into profiles behind the household firebreak."""
    fragments = [validate_fragment(f) for f in fragments]
    ids = [f["fragment_id"] for f in fragments]
    if len(set(ids)) != len(ids):
        raise SchemaError("duplicate fragment_id")
    by_id = {f["fragment_id"]: f for f in fragments}

    # Every pair of fragments sharing an identity value is a candidate edge.
    holders = defaultdict(list)          # (namespace, value) -> [fragment_id]
    for frag in fragments:
        for ns, value in frag["identities"].items():
            holders[(ns, value)].append(frag["fragment_id"])
    edges = []                            # (namespace, value, frag_a, frag_b)
    for (ns, value), fids in holders.items():
        fids = sorted(fids)
        for other in fids[1:]:
            edges.append((ns, value, fids[0], other))
    edges.sort(key=lambda e: (NAMESPACE_ORDER[e[0]], e[1], e[2], e[3]))

    # Contested identities: one email/phone/ECID value sitting directly on
    # fragments carrying two distinct CRM (or loyalty) ids. The household
    # email on both spouses' CRM records is the canonical case. Such a
    # value is evidence of a household, not a person, so it merges nobody.
    contested = {}
    for (ns, value), fids in holders.items():
        if ns in STRONG_NAMESPACES:
            continue
        strong = _strong_ids_of([by_id[f] for f in fids])
        collisions = [f"{s}={v}" for s in STRONG_NAMESPACES
                      for v in sorted(strong.get(s, set()))
                      if len(strong.get(s, set())) > 1]
        if collisions:
            contested[(ns, value)] = sorted(set(collisions))

    uf = _UnionFind(ids)
    members = {fid: [fid] for fid in ids}   # root -> fragment ids

    def component_strong(root):
        return _strong_ids_of([by_id[f] for f in members[root]])

    blocked, accepted = [], []

    def try_union(ns, value, a, b, reason_if_blocked="distinct_strong_ids"):
        ra, rb = uf.find(a), uf.find(b)
        if ra == rb:
            accepted.append((a, ns, value, b))
            return True
        collisions = _would_collide(component_strong(ra), component_strong(rb))
        if collisions:
            blocked.append(BlockedMerge(a, b, ns, value,
                                        reason_if_blocked, collisions))
            return False
        uf.union(ra, rb)
        accepted.append((a, ns, value, b))
        return True

    # Component membership is rebuilt from the union-find before every
    # guarded union, so the guard always sees current strong ids.
    def rebuild_members():
        nonlocal members
        members = defaultdict(list)
        for fid in ids:
            members[uf.find(fid)].append(fid)
        members = dict(members)

    # Phase 1: strong, then medium identities. Contested values merge nobody.
    for ns, value, a, b in edges:
        if ns in WEAK_NAMESPACES:
            continue
        if (ns, value) in contested:
            blocked.append(BlockedMerge(a, b, ns, value, "contested_identity",
                                        contested[(ns, value)]))
            continue
        rebuild_members()
        try_union(ns, value, a, b)

    # Phase 2: ECIDs. An ECID touching two distinct resolved people is a
    # shared household device: block it as a bridge and quarantine any
    # fragment that carries only that ECID, instead of crediting the
    # tablet's activity to whichever spouse merged first.
    rebuild_members()
    shared_devices = []
    ecid_values = sorted({v for (ns, v) in holders if ns == "ECID"})
    shared_ecids = set()
    for ecid in ecid_values:
        roots = {uf.find(f) for f in holders[("ECID", ecid)]}
        strong_people = [r for r in roots if component_strong(r)]
        # Distinct people = strong components that would collide.
        collision = None
        for i, r1 in enumerate(strong_people):
            for r2 in strong_people[i + 1:]:
                collision = _would_collide(component_strong(r1),
                                           component_strong(r2))
                if collision:
                    break
            if collision:
                break
        if collision:
            shared_ecids.add(ecid)
            shared_devices.append(ecid)
    for ns, value, a, b in edges:
        if ns not in WEAK_NAMESPACES:
            continue
        rebuild_members()
        if value in shared_ecids:
            ra, rb = uf.find(a), uf.find(b)
            a_anon = not component_strong(ra)
            b_anon = not component_strong(rb)
            if a_anon and b_anon:
                # Tablet-only fragments cluster together, quarantined —
                # they belong to the household, not to a named person.
                try_union(ns, value, a, b)
            else:
                collisions = _would_collide(component_strong(ra),
                                            component_strong(rb)) or \
                    sorted(f"{s}={v}" for s, vals in
                           component_strong(ra if not a_anon else rb).items()
                           for v in vals)
                blocked.append(BlockedMerge(a, b, ns, value, "shared_device",
                                            collisions))
            continue
        try_union(ns, value, a, b)

    # Build profiles with merge-policy attribute precedence.
    rebuild_members()
    profiles = []
    for root, fids in members.items():
        frags = [by_id[f] for f in sorted(fids)]
        identities = defaultdict(set)
        for frag in frags:
            for ns, value in frag["identities"].items():
                identities[ns].add(value)
        identities = {ns: sorted(vals) for ns, vals in sorted(identities.items())}

        ordered = sorted(frags, key=lambda f: (SOURCE_PRIORITY[f["source"]],
                                               f["timestamp"], f["fragment_id"]))
        attributes, winners = {}, {}
        for frag in ordered:  # lowest precedence first; higher overwrites
            for key, val in frag["attributes"].items():
                attributes[key] = val
                winners[key] = frag["fragment_id"]
        conflicts = []
        for key in sorted(attributes):
            seen = {f["fragment_id"]: f["attributes"][key] for f in frags
                    if key in f["attributes"]}
            if len(set(map(repr, seen.values()))) > 1:
                conflicts.append({
                    "attribute": key,
                    "winner_fragment": winners[key],
                    "winner_value": attributes[key],
                    "losing_values": {fid: v for fid, v in sorted(seen.items())
                                      if fid != winners[key]},
                })

        has_strong = any(ns in identities for ns in STRONG_NAMESPACES)
        only_shared_ecid = (
            set(identities) == {"ECID"}
            and identities["ECID"][0] in shared_ecids
        )
        if has_strong:
            kind = "person"
            pid = (identities.get("crm", [None])[0]
                   or identities.get("loyalty", [None])[0])
        elif only_shared_ecid:
            kind, pid = "shared_device", f"shared-device:{identities['ECID'][0]}"
        elif len(frags) == 1:
            kind = "orphan"
            ns, value = next(iter(frags[0]["identities"].items()))
            pid = f"orphan:{ns}={value}"
        else:
            kind = "anonymous"
            ns = sorted(identities)[0]
            pid = f"anonymous:{ns}={identities[ns][0]}"
        profiles.append(ResolvedProfile(
            profile_id=pid, kind=kind, identities=identities,
            attributes=attributes,
            fragment_ids=sorted(fids), attribute_conflicts=conflicts))

    profiles.sort(key=lambda p: p.profile_id)
    blocked.sort(key=lambda b: (b.namespace, b.value, b.fragment_a, b.fragment_b))
    return Resolution(
        profiles=profiles,
        blocked_merges=blocked,
        contested_identities=sorted(
            (ns, value, strong) for (ns, value), strong in contested.items()),
        shared_devices=sorted(shared_devices),
        _accepted_edges=accepted,
        _fragment_ids=set(ids),
    )


# ---------------------------------------------------------------------------
# Baselines the benchmark measures against
# ---------------------------------------------------------------------------

def naive_transitive_groups(fragments):
    """The crowded-generic approach: every shared identity merges, ECID and
    household email included. This is what collapses the household."""
    fragments = [validate_fragment(f) for f in fragments]
    uf = _UnionFind([f["fragment_id"] for f in fragments])
    holders = defaultdict(list)
    for frag in fragments:
        for ns, value in frag["identities"].items():
            holders[(ns, value)].append(frag["fragment_id"])
    for fids in holders.values():
        for other in fids[1:]:
            uf.union(fids[0], other)
    groups = defaultdict(list)
    for frag in fragments:
        groups[uf.find(frag["fragment_id"])].append(frag["fragment_id"])
    return [sorted(g) for g in groups.values()]


def email_only_groups(fragments):
    """Exact-email-only matching: fragments merge iff they share an email;
    anything without an email is its own profile. Never over-merges a
    device, but shatters every person who shows up on mobile/loyalty."""
    fragments = [validate_fragment(f) for f in fragments]
    uf = _UnionFind([f["fragment_id"] for f in fragments])
    holders = defaultdict(list)
    for frag in fragments:
        email = frag["identities"].get("email")
        if email:
            holders[email].append(frag["fragment_id"])
    for fids in holders.values():
        for other in fids[1:]:
            uf.union(fids[0], other)
    groups = defaultdict(list)
    for frag in fragments:
        groups[uf.find(frag["fragment_id"])].append(frag["fragment_id"])
    return [sorted(g) for g in groups.values()]


# ---------------------------------------------------------------------------
# Synthetic seeded households with planted ground truth
# ---------------------------------------------------------------------------

DAY = 86400


def generate_households(seed=42, n_households=100, now=1_800_000_000):
    """Plant households of 1-3 people who share a tablet ECID; some also
    share a household email and/or landline. Each person appears as CRM,
    web, mobile and (sometimes) loyalty fragments with conflicting stale
    web attributes. A few truly anonymous orphan fragments are planted.

    Returns (fragments, truth) where truth maps fragment_id -> person_id,
    or None for shared-device / orphan fragments that belong to no person.
    The resolver never sees truth; it exists only for scoring."""
    rng = random.Random(seed)
    fragments, truth, people = [], {}, {}
    person_seq = 0
    for h in range(n_households):
        size = rng.choice([1, 2, 2, 2, 3])
        tablet_ecid = f"ECID-tablet-{h:04d}"
        household_email = f"household{h}@example.com"
        landline = f"+15559{h:06d}"
        shares_email = size > 1 and rng.random() < 0.5
        shares_phone = size > 1 and rng.random() < 0.4
        for _ in range(size):
            i = person_seq
            person_seq += 1
            crm_id, loyalty_id = f"CRM-{i:04d}", f"LOY-{i:04d}"
            email, phone = f"person{i}@example.com", f"+1555{i:07d}"
            ecid = f"ECID-{i:04d}-personal"
            city = rng.choice(["Baltimore", "Austin", "Denver", "Chicago"])
            people[crm_id] = {"city": city, "household": h,
                              "anchor_fragment": f"f{i}-crm"}
            planted = [
                (f"f{i}-crm", "crm",
                 {"crm": crm_id, "loyalty": loyalty_id,
                  "email": email, "phone": phone},
                 {"city": city, "tier": rng.choice(["silver", "gold"])},
                 now - 90 * DAY),
                (f"f{i}-web", "web", {"ECID": ecid, "email": email},
                 {"city": "Oldtown"}, now - 2 * DAY),
                (f"f{i}-mobile", "mobile", {"ECID": ecid, "phone": phone},
                 {"city": "Oldtown"}, now - 5 * DAY),
                # Signed in on the shared family tablet: this fragment is
                # genuinely this person's, but its ECID is the household's.
                (f"f{i}-tablet", "web",
                 {"ECID": tablet_ecid, "email": email},
                 {"city": "Oldtown"}, now - DAY),
            ]
            if rng.random() < 0.6:
                planted.append(
                    (f"f{i}-loyalty", "loyalty",
                     {"loyalty": loyalty_id, "phone": phone},
                     {"tier": "gold"}, now - 30 * DAY))
            if shares_email:
                # Household email recorded against this person's CRM id.
                planted.append(
                    (f"f{i}-household-email", "crm",
                     {"crm": crm_id, "email": household_email},
                     {"city": city}, now - 60 * DAY))
            if shares_phone:
                planted.append(
                    (f"f{i}-landline", "call_center",
                     {"crm": crm_id, "phone": landline},
                     {}, now - 45 * DAY))
            for fid, source, identities, attributes, ts in planted:
                fragments.append({"fragment_id": fid, "source": source,
                                  "identities": identities,
                                  "attributes": attributes, "timestamp": ts})
                truth[fid] = crm_id
        # Anonymous activity on the shared tablet: belongs to the household,
        # to no identifiable person. Correct handling = quarantine.
        if size > 1:
            fid = f"h{h}-tablet-anon"
            fragments.append({"fragment_id": fid, "source": "web",
                              "identities": {"ECID": tablet_ecid},
                              "attributes": {"city": "Oldtown"},
                              "timestamp": now - 3600})
            truth[fid] = None
    # True orphans: a lone ECID that shares nothing with anyone.
    for k in range(max(1, n_households // 10)):
        fid = f"orphan-{k}"
        fragments.append({"fragment_id": fid, "source": "web",
                          "identities": {"ECID": f"ECID-orphan-{k}"},
                          "attributes": {}, "timestamp": now - DAY})
        truth[fid] = None
    rng.shuffle(fragments)
    return fragments, truth, people


def _score_groups(groups, truth, people, fragments_by_id):
    """Score a grouping (list of fragment-id lists) against planted truth."""
    false_merge_profiles = 0       # profiles containing >=2 true people
    people_collapsed = set()       # true people swallowed into such a profile
    correctly_assigned = 0         # person fragments in a profile of only them
    person_fragments = sum(1 for v in truth.values() if v is not None)
    unassigned_correct = 0         # None-truth fragments kept out of person profiles
    unassigned_total = sum(1 for v in truth.values() if v is None)
    city_correct = city_total = 0
    group_of = {f: group for group in groups for f in group}
    for group in groups:
        owners = {truth[f] for f in group if truth[f] is not None}
        if len(owners) > 1:
            false_merge_profiles += 1
            people_collapsed |= owners
        elif len(owners) == 1:
            owner = next(iter(owners))
            # A fragment counts as assigned only if it actually joined the
            # person's anchor (CRM) fragment — a lone mobile fragment that
            # never merged is a duplicate profile, not a success.
            if people[owner]["anchor_fragment"] in group:
                correctly_assigned += sum(
                    1 for f in group if truth[f] == owner)
        if not owners:
            unassigned_correct += len(group)
    # Attribute correctness is per true person: look at whichever profile
    # holds their CRM anchor and check its merged city. In a collapsed
    # household profile at most one member's city can win.
    for owner, info in people.items():
        group = group_of[info["anchor_fragment"]]
        ordered = sorted((fragments_by_id[f] for f in group),
                         key=lambda f: (SOURCE_PRIORITY[f["source"]],
                                        f["timestamp"], f["fragment_id"]))
        merged = {}
        for frag in ordered:
            merged.update(frag["attributes"])
        city_total += 1
        city_correct += merged.get("city") == info["city"]
    return {
        "profiles": len(groups),
        "false_merge_profiles": false_merge_profiles,
        "people_collapsed": len(people_collapsed),
        "fragment_assignment_recall": round(
            correctly_assigned / person_fragments, 4) if person_fragments else 1.0,
        "unassigned_correctly_kept_out": f"{unassigned_correct}/{unassigned_total}",
        "city_attribute_correct": f"{city_correct}/{city_total}",
    }


def run_benchmark(seed=42, n_households=100) -> dict:
    fragments, truth, people = generate_households(seed=seed,
                                                   n_households=n_households)
    by_id = {f["fragment_id"]: validate_fragment(f) for f in fragments}
    resolution = resolve(fragments)

    firebreak = _score_groups([p.fragment_ids for p in resolution.profiles],
                              truth, people, by_id)
    naive = _score_groups(naive_transitive_groups(fragments), truth, people, by_id)
    email_only = _score_groups(email_only_groups(fragments), truth, people, by_id)
    kinds = defaultdict(int)
    for p in resolution.profiles:
        kinds[p.kind] += 1
    return {
        "seed": seed,
        "households": n_households,
        "true_people": len(people),
        "fragments": len(fragments),
        "firebreak": firebreak,
        "naive_transitive": naive,
        "email_only": email_only,
        "profile_kinds": dict(sorted(kinds.items())),
        "blocked_merges": len(resolution.blocked_merges),
        "contested_identities": len(resolution.contested_identities),
        "shared_devices_detected": len(resolution.shared_devices),
        "duplicate_fragments_merged": len(fragments) - len(resolution.profiles),
    }


def print_benchmark(result: dict) -> None:
    fb, nv, em = (result["firebreak"], result["naive_transitive"],
                  result["email_only"])
    print("household-identity-firebreak — seeded benchmark vs baselines")
    print(f"  seed={result['seed']}  households={result['households']}  "
          f"true people={result['true_people']}  fragments={result['fragments']}")
    print(f"  {'metric':<42}{'firebreak':>12}{'naive':>12}{'email-only':>12}")
    rows = [
        ("profiles produced", "profiles"),
        ("FALSE-MERGE profiles (>=2 people)", "false_merge_profiles"),
        ("true people collapsed into another", "people_collapsed"),
        ("fragment assignment recall", "fragment_assignment_recall"),
        ("shared/orphan kept out of profiles", "unassigned_correctly_kept_out"),
        ("merged city attribute correct", "city_attribute_correct"),
    ]
    for label, key in rows:
        print(f"  {label:<42}{str(fb[key]):>12}{str(nv[key]):>12}{str(em[key]):>12}")
    print(f"  profile kinds: {result['profile_kinds']}")
    print(f"  merges blocked by the firebreak: {result['blocked_merges']}  "
          f"(contested identities: {result['contested_identities']}, "
          f"shared devices detected: {result['shared_devices_detected']})")


# ---------------------------------------------------------------------------
# Demo / CLI
# ---------------------------------------------------------------------------

def demo() -> None:
    now = 1_800_000_000
    fragments = [
        # Ana and Ben: distinct CRM customers, one household.
        {"fragment_id": "ana-crm", "source": "crm",
         "identities": {"crm": "CRM-1", "loyalty": "LOY-1",
                        "email": "ana@example.com", "phone": "+15550001111"},
         "attributes": {"city": "Baltimore", "consent": "opt_in"},
         "timestamp": now - 90 * DAY},
        {"fragment_id": "ben-crm", "source": "crm",
         "identities": {"crm": "CRM-2", "loyalty": "LOY-2",
                        "email": "ben@example.com", "phone": "+15550002222"},
         "attributes": {"city": "Austin", "consent": "opt_out"},
         "timestamp": now - 90 * DAY},
        # Both signed in on the family tablet; both CRM records also carry
        # the household email. Naive transitive merging collapses them here.
        {"fragment_id": "ana-tablet", "source": "web",
         "identities": {"ECID": "ECID-tablet", "email": "ana@example.com"},
         "attributes": {"city": "Oldtown"}, "timestamp": now - DAY},
        {"fragment_id": "ben-tablet", "source": "web",
         "identities": {"ECID": "ECID-tablet", "email": "ben@example.com"},
         "attributes": {"city": "Oldtown"}, "timestamp": now - DAY},
        {"fragment_id": "ana-household", "source": "crm",
         "identities": {"crm": "CRM-1", "email": "family@example.com"},
         "attributes": {}, "timestamp": now - 60 * DAY},
        {"fragment_id": "ben-household", "source": "crm",
         "identities": {"crm": "CRM-2", "email": "family@example.com"},
         "attributes": {}, "timestamp": now - 60 * DAY},
        # Anonymous tablet browsing + a true orphan.
        {"fragment_id": "tablet-anon", "source": "web",
         "identities": {"ECID": "ECID-tablet"},
         "attributes": {}, "timestamp": now - 3600},
        {"fragment_id": "orphan-1", "source": "mobile",
         "identities": {"ECID": "ECID-nobody"},
         "attributes": {}, "timestamp": now - DAY},
    ]
    resolution = resolve(fragments)
    for p in resolution.profiles:
        print(f"{p.kind:<14} {p.profile_id:<28} fragments={p.fragment_ids} "
              f"city={p.attributes.get('city')}")
    print("\nblocked merges (the firebreak doing its job):")
    for b in resolution.blocked_merges:
        print(f"  {b.fragment_a} x {b.fragment_b} via {b.namespace}={b.value}: "
              f"{b.reason}, would have joined {b.strong_ids}")
    print("\nexplain ana-crm -> ana-tablet:",
          resolution.explain_merge("ana-crm", "ana-tablet"))
    print("why ana-crm and ben-crm are separate:",
          resolution.explain_not_merged("ana-crm", "ben-crm"))
    naive = naive_transitive_groups(fragments)
    print(f"\nnaive transitive merging would produce {len(naive)} profiles "
          f"from these {len(fragments)} fragments — Ana and Ben collapsed "
          f"into one, opt-out and all.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--demo", action="store_true", help="small walkthrough")
    parser.add_argument("--benchmark", action="store_true",
                        help="seeded benchmark vs naive + email-only baselines")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--households", type=int, default=100)
    parser.add_argument("--file", help="JSON file: list of fragments, or {fragments: [...]}")
    args = parser.parse_args(argv)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            data = json.load(fh)
        fragments = data["fragments"] if isinstance(data, dict) else data
        resolution = resolve(fragments)
        for p in resolution.profiles:
            print(f"{p.kind:<14} {p.profile_id:<28} fragments={p.fragment_ids}")
        print(f"blocked merges: {len(resolution.blocked_merges)}  "
              f"contested identities: {len(resolution.contested_identities)}  "
              f"shared devices: {resolution.shared_devices}")
        return 0
    if args.benchmark:
        print_benchmark(run_benchmark(seed=args.seed,
                                      n_households=args.households))
        return 0
    demo()
    return 0


if __name__ == "__main__":
    sys.exit(main())
