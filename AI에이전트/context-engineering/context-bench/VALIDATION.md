# Validation

2026-12-23 · Python 3.12.16 (stdlib only)

- Unit tests: **19 passed** (`python -m unittest discover -s tests -v`).
- Quality end-to-end OFFLINE mock: 2 cases × checkpoints 1,3 × all supported placements × full/structured/summary × 3 APIs: **324 result rows, 336 mock adapter attempts** (12 shared summary calls), report generated and paired contrasts confirmed (API, placement, history, tool role).
- Cache end-to-end OFFLINE mock: one case/checkpoint, 3 APIs, two conditions, 3 iterations: **18 rows / 18 mock calls**; report generated. Explicit marker wire tested; cache usage intentionally unknown in mock.
- Responses native diagnostic OFFLINE mock: **4 rows / 6 mock calls** (2 shared parents), report generated. Verified previous_response_id/resend/omit/manual request shapes.
- Hard call budget rejected an oversized live plan before credential lookup/network access.
- Dataset regeneration deterministic; SHA256 `adf8c4020222549e5a6e7730225327ad1703e6f16b2477e8d0d2214e92155b59`.
- Live HTTP transport unit tested with a mocked HTTP reply and inspected request URL/header/payload. The remaining tests verify tool call ID connection, reference/policy uniqueness, cache mode shape, score strictness, usage normalization, matched comparison, summary sharing, and history state reconstruction.

**No real paid provider API request was performed.** The official document contracts informed adapters; API payload acceptance on a specific model/account, policy rates, accuracy, actual tokens, cache effects, latency, and real-world validity remain to be measured by the live commands in README. Mock rows are wiring/aggregation tests, not model performance. No real or private finance data was sent anywhere.
