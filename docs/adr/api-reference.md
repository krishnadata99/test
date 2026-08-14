# URL Shortener — API reference

Version `1.0.0`. Generated from the live OpenAPI
document by the `documentation_writer` agent; do not edit by hand.

## Endpoints

### `POST /api/v1/links`

Create a short link.

| Parameter | In | Required | Description |
|-----------|----|----------|-------------|
| `Idempotency-Key` | header | no |  |

Responses: `201` Successful Response, `422` Validation Error

### `DELETE /api/v1/links/{code}`

Soft-delete a link.

| Parameter | In | Required | Description |
|-----------|----|----------|-------------|
| `code` | path | yes |  |

Responses: `204` Successful Response, `422` Validation Error

### `GET /api/v1/links/{code}`

Fetch link metadata.

| Parameter | In | Required | Description |
|-----------|----|----------|-------------|
| `code` | path | yes |  |

Responses: `200` Successful Response, `422` Validation Error

### `GET /api/v1/links/{code}/stats`

Click analytics for a link.

| Parameter | In | Required | Description |
|-----------|----|----------|-------------|
| `code` | path | yes |  |
| `window_days` | query | no |  |

Responses: `200` Successful Response, `422` Validation Error

### `GET /healthz`

Liveness.

Responses: `200` Successful Response

### `GET /metrics`

Metrics.

Responses: `200` Successful Response

### `GET /readyz`

Readiness.

Responses: `200` Successful Response

### `GET /{code}`

Follow a short link.

| Parameter | In | Required | Description |
|-----------|----|----------|-------------|
| `code` | path | yes |  |

Responses: `302` Redirect to the target URL, `307` Successful Response, `404` Unknown code, `410` Expired or deleted, `422` Validation Error

## Worked example

```bash
# Create
curl -sS -X POST http://localhost:8000/api/v1/links \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: 9f2c1e' \
  -d '{"target_url": "https://example.com/a/very/long/path", "ttl_seconds": 3600}'

# Follow (302)
curl -sS -i http://localhost:8000/<code>

# Statistics
curl -sS http://localhost:8000/api/v1/links/<code>/stats | jq

# Delete (subsequent follows return 410)
curl -sS -X DELETE -i http://localhost:8000/api/v1/links/<code>
```

## Error model

Every error shares one envelope:

```json
{"error": {"code": "unsafe_url", "message": "...", "details": {}}}
```

| Status | `code` | Meaning |
|--------|--------|---------|
| 409 | `alias_unavailable` | The requested alias is taken or reserved. |
| 409 | `idempotency_conflict` | Key replayed with a different body. |
| 410 | `link_gone` | The link existed and is now expired or deleted. |
| 422 | `unsafe_url` | The target failed a security guardrail. |
| 429 | `rate_limited` | Token bucket exhausted; see `Retry-After`. |
| 503 | `code_allocation_failed` | Keyspace saturated; widen `code_length`. |
