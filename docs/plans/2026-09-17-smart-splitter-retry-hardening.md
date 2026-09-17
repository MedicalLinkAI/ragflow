# SmartSplitter retry hardening follow-up

## Context

The `hotfix/ragflow-zero-chunk-false-success` release is intentionally limited
to stopping false-success reporting and adding one immediate corrective
SmartSplitter call for unusable model output. It does not introduce whole-task
automatic retries.

## Deferred work

- Add bounded LLM transport retries for HTTP 429 and retryable 5xx responses.
- Add retry classification for connection failures and timeouts.
- Replace the current wide random retry delay with an explicit, testable
  backoff policy and configuration.
- Distinguish unsupported/out-of-domain documents from transient empty segment
  responses. Product quality inspection reports must not be coerced into the
  clinical `LabReport` model.
- Add an explicit task-level retry state and policy for retryable failures.
  Intermediate attempts must not write terminal `progress=-1`.
- Requeue atomically and idempotently; do not use missing ACK or stale-message
  recovery as a business retry mechanism.
- Define maximum attempts, delay schedule, retry observability, and terminal
  error reporting.
- Add regression tests for:
  - invalid JSON followed by a valid SmartSplitter response;
  - invalid segment schema followed by a valid response;
  - 429, retryable 5xx, connection interruption, and timeout;
  - retry exhaustion and terminal failure;
  - unsupported document types that must not retry;
  - task retry state transitions and duplicate-delivery safety.
- Run a real-chain regression with an in-scope medical bad case that first
  produces an unusable response and then recovers.

## Exit criteria

- Retryable and terminal error classes are explicit and covered by tests.
- Retry configuration is present in the deployed pipeline rather than relying
  on component defaults.
- A failed intermediate attempt remains visible as retrying, not completed or
  terminally failed.
- The final task state, Redis acknowledgement, and indexed chunk count agree.
- Unsupported documents terminate without contaminating clinical retrieval.
