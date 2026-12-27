# Blind proposal coordination

Campaign factories (`SearchOptions.build` / `from_spec`) and `SearchPortfolio`
default to blind, seed-only LLM proposal context. This is a **prompt boundary**,
not a workload sandbox, information-theoretic privacy, or a cryptographic guarantee.

Blind arms receive the user objective, metric/direction, declared seed artifact
or source, and request instructions. They do not receive another arm's drafts,
hypotheses, scores, IDs, nearest-neighbor hints, global scratchpad, evolved
research program, contrastive context, adaptive summaries, or diagnosis logs.
Final text and crossover prompt construction uses an allowlist, including after
memory replay. Structural rejection retries return a generic message, with the
existing bounded edit-retry and timeout budgets. Blind arms do not run the shared
meta-model call. Opted-out arms may still run it.

Low-level standalone `TextRewrite` / `CodeDiff` / `CodeCrossover` retain their
legacy API behavior outside a portfolio. Use a portfolio for the campaign
boundary; `configure_context` and `set_context_history` are coordinator interfaces,
not authorization supplied by a model. Custom operators are trusted plugins,
not covered by the built-in LLM prompt boundary.

## Configuration

~~~yaml
search:
  objective: Improve the declared search metric
  operators: [llm-text-rewrite]
  context:
    blind: true
    own_history: false
    shared_history: false
    coordination: true
    retrieval_k: 5
    retrieval_scan: 256
    retrieval_chars: 8000
    reservation_seconds: 60.0
    reservation_capacity: 1024
    similarity_threshold: null
  models:
    - provider: ollama
      model: model-a
      context:
        own_history: true
    - provider: ollama
      model: model-b
      operator_context:
        llm-text-rewrite:
          shared_history: true
          retrieval_k: 3
~~~

Overrides merge only explicitly supplied fields, in this order: campaign context,
campaign `operator_context`, model context, model `operator_context`.
Unknown policy fields, invalid booleans, out-of-range bounds and nonfinite numbers
are rejected. A campaign can opt out with `blind: false`; set
`coordination: false` too for the former admission behavior. These are independent
switches. Non-model operators retain their existing parent-selection behavior.

`own_history: true` explicitly permits completed history of the same **operator
arm**, including earlier siblings from that arm. It is not individual-request
isolation. Model entries have distinct arm identities. `shared_history: true`
explicitly permits eligible completed sibling history; it does not enable global
meta-memory or unbounded history. Seed-only mode deliberately trades adaptive
learning for the narrower boundary. No domain playbooks or strategy genes are added.

## Bounded provenance retrieval

Retrieval scans at most the latest `retrieval_scan` accepted search observations.
Before ranking it filters campaign identity, success, finite objective metric,
ownership policy, pending recipes, and disqualified/falsified/verifier-excluded
recipe keys. Failed, foreign-campaign and in-flight candidates cannot contribute
citations. Declared user seeds remain available even while their trials run.

Ranking is the number of distinct eligible children citing each candidate through
parent links, descending, then candidate ID ascending. Results carry
`source_candidate_id`, eligible parent IDs, local lineage citation count, the
declared search metric and artifact. This is reproducible provenance ranking,
**not scientific citation impact or evidence of improvement**. At most
`retrieval_k` rows and `retrieval_chars` serialized row characters are emitted.
Oversized rows are skipped. No PageRank, external corpus or approximate index is used.

Only the search metric is emitted. Arbitrary feedback, other metrics, rationales,
errors and logs are not retrieved because they can contain held-out information.
The caller must supply search-stage observations, not held-out observations
mislabelled with the search metric. Artifacts/objectives supplied by the caller
remain trusted input; this boundary cannot detect secrets embedded in them.

## Coordinator admission and recovery

A process-local locked reservation book rejects exact recipe overlap among live
leases without giving the proposer peer details. The optional
`similarity_threshold` uses the existing exact structural fingerprint and Jaccard
similarity (no LSH) across live leases. This does not replace or change the
existing novelty filter contract. Fingerprints neither prove orthogonal semantic
directions nor conceal information from a coordinator.

Admission never waits or retries internally. The coordinator processes returned
proposals in its existing job order; capacity is finite and saturation returns no
admission. Terminal completion, explicit discard and expiry release leases.
Retryable failed/lost attempts retain their lease until a terminal result or expiry.
Release is fenced by the issued recipe/seed/fidelity identity, so an expired
issuance cannot remove a newer seed or fidelity's reservation. Resume
rebuilds leases for restored trials; expired leases are not revived from memory
checkpoints. Existing durable issued-trial identities still prevent exact trial
reissue. Expiry is not proof that a workload stopped. This is one coordinator's
bounded overlap suppression, not a distributed queue or a guarantee that every
arm will get an admission under an adversarial duplicate stream.

The loop owner must call:
- `set_context_exclusions(recipe_keys)` before each ask, including after loading
  verifier rejections on resume. Use `candidate_key` values, not candidate IDs.
  With `spec.verify` configured, historical retrieval fails closed until this
  hook is first called. Subsequent new rejection decisions require a new call.
- `discard(candidate)` for static rejects or cancelled, not-submitted proposals
  to release their transient lease promptly. Expiry remains a bounded fallback.
  This does not erase durable issuance accounting.

These hooks do not require a schema or protocol change.

## Warm workers and external providers

Reuse the existing `WarmBackend`; no new execution stack is introduced.
Persistent warm processes can retain previous candidate state and observe shared
files, environment, logs or caches. A process reset or an isolated workload/runtime
is required when that state is sensitive. Prompt filtering does not isolate
workloads, CLI-agent filesystem access, model-provider sessions, or an external
provider's retention. In particular a stateful external provider reused by blind
and nonblind arms cannot promise isolation. Use independently isolated provider
sessions if that property is needed.

## Evidence

Synthetic tests cover concurrent provider prompts with private sentinels,
stale/replayed memory, code crossover, generic novelty retries, diagnosis
suppression, opt-out compatibility, model/operator overrides, pre-ranking
eligibility, pending-work recovery and atomic reservation expiry/release.
These are local functional tests, not live-provider qualification or a scientific
diversity claim.
