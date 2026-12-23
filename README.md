# household-identity-firebreak

Identity resolution has a failure mode that "merge everything that shares
an identity" demos never show: **over-merging**. A family shares a tablet
(one ECID), a household email, and a landline. Plain transitive merging
treats each shared identity as proof of "same person", so the tablet
bridges two distinct CRM customers and they collapse into one profile —
one person's consent, attributes, and journey state contaminate the
other's. This project builds the guardrail: a firebreak that lets real
duplicates merge while refusing, with an audit trail, any merge that
would join two distinct people through a shared household identity.

**This is not Adobe software.** It makes no Adobe API calls and uses no
employer or customer data. It is a local, stdlib-only model of the
identity-graph concepts an Adobe Experience Platform / Real-Time CDP
consultant designs around (identity namespaces, merge policies, profile
fragments), narrowed to this one failure mode, on synthetic seeded data.

## Why this exists

Under-merging (one person, three profiles) wastes ad spend. Over-merging
is worse: it is a privacy and consent incident. If Ben opted out and Ana
didn't, a collapsed household profile either messages Ben illegally or
suppresses Ana wrongly — and every downstream audience, journey, and
activation inherits the error. The interesting design question is not
"how do fragments merge?" but "which shared identities are *not* allowed
to merge people, and what happens to the fragments caught in between?"

## Run it

```bash
python3 identity_firebreak.py --demo        # Ana/Ben household walkthrough
python3 identity_firebreak.py --benchmark   # seeded benchmark vs two baselines
python3 identity_firebreak.py --file sample_fragments.json
python3 -m unittest test_identity_firebreak -v   # 31 tests, stdlib only
```

No dependencies, no network, no API key. Python 3.10+.

## How the firebreak works

- **Trust tiers per namespace.** CRM id and loyalty id are *strong*
  (person-level); email and phone are *medium* (usually a person,
  sometimes a household); ECID is *weak* (a device/browser, routinely
  shared). Candidate merges are considered strongest-first, so a weak
  identity never forms the bridge before strong identities have spoken.
- **Collision guard.** A merge that would put two distinct CRM ids (or
  two distinct loyalty ids) in one profile is blocked and recorded in
  `blocked_merges` with the shared identity and the ids that would have
  collided. This also stops transitive chains (A —phone→ web —email→ B)
  where no single identity looks contested.
- **Contested identities.** An email/phone value sitting directly on
  fragments carrying two distinct CRM ids — the household email on both
  spouses' CRM records — is contested: it merges nobody, and a fragment
  carrying *only* that identity (e.g. a POS record) is quarantined
  rather than credited to whichever spouse merged first.
- **Shared devices.** An ECID touching two distinct resolved people is a
  shared household device. Its bridge merges are blocked; signed-in
  tablet fragments still join their own person via personal email, while
  anonymous tablet activity clusters in a quarantined `shared_device`
  profile instead of being attributed to a named person.
- **Orphans stay orphans.** A fragment sharing no identity with anyone
  is left unlinked. Nothing is force-merged to tidy the profile count.
- **Merge policy + conflicts.** Attributes resolve by source precedence
  (CRM > loyalty > call center > POS > mobile > web), then latest
  timestamp, then fragment id — deterministic under input shuffling.
  Every attribute conflict records the winner and the losing values.
- **Explainability.** `explain_merge(a, b)` returns the path of shared
  identities linking two fragments; `explain_not_merged(a, b)` names the
  blocked merge that kept two profiles separate. Identity values are
  normalized first (email case, phone punctuation) so formatting
  differences don't cause under-merging.

## Measured against two baselines

Seeded synthetic benchmark (`--benchmark`, seed 42): 100 households,
199 true people planted as 1,175 fragments. Multi-person households
share a tablet ECID; about half also share a household email and/or
landline recorded against each member's CRM id. Anonymous tablet and
orphan fragments are planted with no true owner. "Fragment assignment
recall" counts a fragment only if it joined its person's CRM anchor
profile containing no one else.

| Metric | Firebreak | Naive transitive (merge on any shared identity) | Exact-email-only |
| --- | ---: | ---: | ---: |
| Profiles produced | 289 (199 people + 80 shared-device + 10 orphan) | 110 | 723 |
| **False-merge profiles (≥2 true people)** | **0** | **80** | **43** |
| True people collapsed into someone else | **0** | 179 of 199 | 97 |
| Fragment assignment recall | 1.000 | 0.083 | 0.550 |
| Shared-device/orphan fragments kept out of person profiles | 90/90 | 10/90 | 90/90 |
| Merged `city` correct per person (CRM beats stale web) | 199/199 | 135/199 | 199/199 |

The two baselines fail in opposite directions, which is the point:
naive transitive merging collapses nearly every multi-person household
(and even email-only matching collapses 43, via the household email),
while email-only matching shatters each person into ~3.6 profiles
because mobile and loyalty fragments carry no email. The firebreak
blocked 280 merges in this run, detecting 79 contested identities and
80 shared devices. Reproduce with `python3 identity_firebreak.py
--benchmark`; a second seed (`--seed 7 --households 250`, 501 people)
also gives 0 false merges vs 202 naive / 101 email-only.

## Architecture

```
fragments ──validate + normalize──▶ candidate edges (shared identity values)
                                          │ strongest namespace first
                          ┌───────────────┴────────────────┐
                          ▼                                ▼
                 phase 1: strong + medium          phase 2: ECID (weak)
                 contested values merge nobody     shared device? block bridge,
                 collision guard on every union    quarantine anonymous cluster
                          └───────────────┬────────────────┘
                                          ▼
              profiles: person / anonymous / shared_device / orphan
              + merge-policy attributes + attribute conflicts
              + blocked-merge audit trail + explain-merge paths
```

Single file, `identity_firebreak.py`; tests in
`test_identity_firebreak.py` (31 tests: schema/normalization, household
collapse prevention, contested identities, shared-device quarantine,
transitive-chain blocking, orphans, merge policy, explain paths,
determinism, benchmark invariants on two seeds).

## Limits — say this in an interview

This is a local model of identity-graph *concepts*, not Adobe Experience
Platform's Identity Service: no Adobe API, no XDM schema registry, no
streaming ingestion, no profile store at scale, and every record is
synthetic. The planted truth also matches the policy's assumptions —
in the benchmark a shared ECID really is a household device and a
contested email really is shared, so recall of 1.000 says the guard
implements its own rules correctly, not that real data is this clean.
Real deployments face harder calls this model deliberately simplifies:
a person can legitimately hold two CRM ids after an account merge
(here that is always treated as two people), identity values get
recycled (a reassigned phone number), probabilistic matching and
namespace governance in AEP decide which identities are even eligible
to link profiles, and unmerging an already-collapsed profile in a real
profile store is far harder than refusing the merge up front. What the
project does show is the design stance: shared-device and household
identities must not be allowed to collapse distinct strong identities,
the fragments caught in between should be quarantined rather than
arbitrarily attributed, and every refused merge should be explainable.

## Skills this shows

Adobe Experience Platform concepts (identity namespaces and graph
design, profile fragments, merge policies), Real-Time CDP profile
quality, consent-risk reasoning, Python, unit testing, and benchmarking
against planted ground truth with two baselines. All are on the author's
resume; no employer data, systems, or proprietary configuration are
used here.
