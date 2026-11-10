# Generic DeepDoc evidence SDK

`deepdoc/parser/evidence_parser.py` exports original text fragments after
OCR/layout/TSR, before paragraph/vertical merges. This opt-in adapter does not
change the legacy parser. `rag/evidence` interprets configured labels, periods,
scope and units and executes restricted Decimal formulas; it contains no finance
metric catalog. Product definitions belong to MedicalLinkAI.

All regions use **displayed CropBox PDF points, with page rotation applied**.
Page indices are zero-based internally; API evidence `page` is one-based. Regions
also include the page dimensions and coordinate space. Callers must refuse to
draw a region against mismatched dimensions. Original source geometry is kept in
the page artifact. Non-default PDF UserUnit is explicitly rejected.

## SDK contract

Requires the standard SDK bearer token. Every operation verifies dataset tenant
ownership and document membership before reading source or cached artifacts.
Prefix: `/api/v1/datasets/{dataset}/documents/{document}/evidence`.

| Operation | Input | Result |
|---|---|---|
| GET base | query `zoomin=3`, optional `generation` | version, page count, completed pages, next page, complete |
| POST `/parse` | `page_from` (zero-based), `page_size` 1–10, `options` | checkpoint status |
| POST `/extract` | `parse_version`, `metrics`, `options`, optional `review_choices` | versioned indicators, summary, dependency results |

`options` must be identical for all calls in a run: `{ "zoomin": 3, "generation": "" }`.
Use a new generation for an explicit full reparse. Parsing all 257 pages with a
batch size of ten takes 26 batches (the last has seven pages). A retry reads the
checkpoint and only computes missing pages. Extraction refuses incomplete
documents or stale parse versions.

Metric example:

```json
{"id":"revenue","name":"营业收入","aliases":["营业收入"],"year":2024,
 "scope":"consolidated","period_kind":"duration","unit":"元","currency":"CNY",
 "source_hints":["合并利润表"],"mode":"direct"}
```

See `schema.py` for the full contract. `column_hints` constrain multi-level
headers; `source_hints` are ordered preferences, rather than mandatory filters.
`row_hints` exactly constrain the additional row axis of a column-oriented metric
table (for example, profit before or after non-recurring items); ordinary metrics
whose identity is already a row label do not have that additional axis. The
product compiler supplies explicit standard row bases for EPS and weighted ROE.
Financial-report titles also establish the reporting year. An explicit statement
of the currency used to prepare the financial statements may supply missing
currency on money tables, with the declaration's original page/region retained;
explicit foreign currency and foreign-currency tables override that inheritance.
For merged amount spans, extraction may refine a DeepDoc fragment using native
PDF words only when every token and its normalized geometry match exactly. The
original page cache stays immutable. The extraction artifact's optional
`source_refinements` records parent line IDs/text/boxes and native child IDs,
text/boxes; evidence may reference those child IDs. This preserves auditable
sub-cell coordinates without proportional splits or another OCR run. A native
text mismatch leaves the original fragment unresolved. Explicit note-column
references are excluded from labels; loss-display instructions are normalized
without dropping meaningful qualifiers such as non-recurring-profit exclusions.
Missing values are never zero. Conflicting best candidates become `needs_review`.
Human review accepts an existing fact ID, without allowing generated numbers or
coordinates. Formulas support arithmetic and sum/avg/min/max/abs, require verified
source inputs, and retain input evidence. Mixed scopes, incompatible units,
unapproved mixed periods and division by zero cannot publish verified values.

The optional explicit `semantic_model` can only select a fact ID from a constrained
pool. The MedicalLinkAI workflow does **not** send this option and calls no external
model by default. Its configuration and actual model call have not been validated.

## Storage and concurrency

V2 note: an opt-in typed extractor now exists alongside the v1 selector above.
POST extract with version=2 requires exactly one metric with an execution strategy,
parse_version, a 32-character attempt_id and retrieval_round 0/1. Its profile is
fixed to Futurefab-MiniMax-M2.7, max_tokens=262144, deadline_seconds=300,
temperature=0, version=2. No alternate model is used. Gateway acceptance of this
token limit has not been integration-tested; errors never lower it silently.

Configure DOCFLOWAI_FIN_MODEL_BASE_URL and DOCFLOWAI_FIN_MODEL_API_KEY only on the
RagFlow API server. Compose forwards them from its environment. GET evidence
advertises v2 and whether the connection is configured, without making a gateway
request. The MedLinkAI feature flag remains off by default.

retrieval.py discovers relevant pages/adjacent context without sample page numbers,
records coverage and a cl100k token estimate (provider usage is authoritative).
typed.py verifies each original value, exact numeric token, unit, year, row/column,
scope and entity set; it executes configured Decimal formulas and generates
summaries from source facts. The model selects source IDs, never coordinates or
verified status. Direct values retain line evidence; computed/summary values use
real table blocks or page evidence, with line evidence on individual inputs.

Artifacts use typed/packets, typed/attempts and typed/results under the authorized
parse prefix. The SDK isolates model capacity from parsing and locks each metric
execution. Same-attempt re-sends return recorded outcomes; failed attempts are
audited but not success-cache entries. Upper orchestration owns bounded retries;
one SDK call contains at most one model attempt. Cache-hit source usage is kept
separate from current billed usage. A bounded two-document cache avoids repeatedly
loading/refining long documents and preserves tenant/manifest/version identities.

V1 and legacy parsers remain compatible. The new test/unit_test/rag/evidence tests
are isolated units/mocks, not API/model/browser acceptance. Runtime model files
are unchanged. Deploy compatible API code before enabling the upper feature flag.

Artifacts are stored under the tenant bucket and
`evidence/v1/{dataset}/{parse_version}`. Parse identity hashes the PDF, parser/model
files, runtime versions and options. Each published page has a checksum. Writes
are read back before a manifest pointer is published. SDK mutations use a Redis
lock and check lock ownership before writing. Busy workers return HTTP 429 with
Retry-After. Clients should retry; smaller batches reduce memory and timeout risk.

Extraction identity includes the parser version, engine source, metric snapshot,
selector version and reviewed choices. Old artifacts are kept for provenance;
automatic cache retention/garbage collection is not implemented.

## Loading and verification

The API auto-discovers `api/apps/sdk/*.py` at startup. **Restart the API process**
after deploying the new module. The API container needs the existing DeepDoc
models, pypdf, OCR/layout/TSR dependencies, Redis and object storage. Existing dev
API and worker mounts include these code paths and model files.

Focused tests live in `test/unit_test/rag/evidence`. Source resolver authorization
tests execute that function in isolation; they do not replace a real token/API
integration check. Geometry tests require pypdf. Product QA and a full annual
report run remain separate acceptance steps.
