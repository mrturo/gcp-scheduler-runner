
# GCP Scheduler Runner

Python Flask service that orchestrates multiple HTTP endpoint executions via the `/execute` endpoint. Supports parallel and sequential execution, email notifications, and template-based configuration. See `.github/copilot-instructions.md` for coding and quality policies.

## Features

- **Parallel execution** using `ThreadPoolExecutor` (default, configurable)
- **Sequential execution** mode for controlled workflows
- **Email notifications** with Gmail SMTP and JSON attachments (optional)
- **cURL-like configurations**: HTTP methods, headers, body, query params, timeouts
- **Template variable substitution**: Separate secrets from configuration using `${VAR_NAME}`
- **Cloud Run IAM authentication** for the private `/execute` endpoint
- Mix simple URLs and complex configurations
- Error handling with detailed reporting
- Health check endpoint for monitoring

## Prerequisites

- Python 3.8+ (see `pyproject.toml` and `envtool.sh`)
- pip (Python package manager)
- Gmail account (for email notifications, optional)
- Google Cloud Platform account (for deployment, optional)

## Installation

```bash
# Clone repository
git clone https://github.com/your-username/gcp-scheduler-runner.git
cd gcp-scheduler-runner

bash envtool.sh install [dev|prod]
```

gcp-scheduler-runner/
## Repository Map

```
gcp-scheduler-runner/
├── src/           # Production code (Flask app, config, HTTP, email, auth, models)
├── test/          # Unit tests (100% coverage required)
├── integration/   # Integration tests
├── prompts/       # AI automation prompts for quality enforcement
├── .github/       # CI/CD workflows, deployment, architecture docs
├── envtool.sh     # Development utility script (all workflows)
├── README.md      # Project documentation
```

## Configuration

### Environment Setup

Create a `.env` file from `.env.example`:

```bash
cp .env.example .env
```

### Authentication

In production, Cloud Run IAM protects the private `/execute` endpoint. Cloud
Scheduler invokes it with OIDC; the application does not require or accept a
static API key for this route. Cloud Run rejects unauthenticated or unauthorized
callers before the request reaches Flask.

`/health` remains unauthenticated for platform health checks. The example task
routes retain their legacy optional application authentication for local use;
they are not the Scheduler entrypoint.

### Outbound workload authentication (PF endpoints)

The runner can call a protected PF endpoint as an approved workload, without a static
API key. An endpoint opts in with a typed `auth` block:

```json
{
  "url": "https://<gateway-host>/reference/sync",
  "method": "POST",
  "auth": { "type": "google_oidc", "audience": "${PF_WORKLOAD_AUDIENCE}" },
  "timeout": 270,
  "max_attempts": 1
}
```

- For every attempt the runner mints a short-lived Google identity token for that
  audience from the metadata server (as the runner's own service account) and sends it
  as `Authorization: Bearer <token>`. The token is never stored, logged, returned by
  `/execute`, or included in the email report. If it cannot be minted, the endpoint fails
  with `workload token unavailable` and the request is not sent.
- The token is only minted for endpoints that carry the `auth` block **and** whose URL is
  `https` on a host listed in `WORKLOAD_TOKEN_HOSTS` (comma-separated). Endpoints without
  `auth` never receive a token. A token request is sent without following redirects.
- `auth.audience` must equal `PF_WORKLOAD_AUDIENCE` exactly; any other audience (for example one sent to `POST /execute`) is a permanent configuration error.
- `PF_WORKLOAD_AUDIENCE` is the audience the gateway proxy expects (a GitHub `GCP`
  environment variable, not a secret). `WORKLOAD_TOKEN_HOSTS` is the gateway host.
- These are permanent configuration errors (nothing is sent, nothing is retried): an
  unknown `auth.type`, a missing or non-string `audience`, a host that is not allowed, a
  configured `Authorization`, `Proxy-Authorization` or `X-API-Key` header together with
  `auth`, any configured `X-Request-ID` header, a `max_attempts` that is not a positive
  integer, and malformed fields (non-object `headers`, non-string `url` or `method`).
  `headers: null` means no headers. For an endpoint with `auth` the URL must also have no
  userinfo, no whitespace, control character or backslash, and port 443 or none; the host
  checked is the one `requests` really contacts.
- Trust boundary: `POST /execute` accepts caller-supplied `endpoints`, so a token is only
  ever minted for a host in `WORKLOAD_TOKEN_HOSTS`; keep that list to the gateway host.
- The runner adds one `X-Request-ID` (a lowercase UUIDv4) per endpoint execution. It is
  the same on every internal retry, appears in the logs and in each result as
  `request_id`.

### Template Variable Substitution

Sensitive credentials are referenced in endpoint configuration using `${VAR_NAME}` syntax. See `.env.example` for usage patterns.

### Endpoint Configuration Formats

Endpoints are configured in `.env` as a JSON array. Supports template variables, simple URLs, and mixed formats. See `.env.example` for real examples.

### Internal Retry Configuration

The service retries **only the endpoints that failed**, not the entire list. This prevents
Cloud Scheduler from duplicating side effects on endpoints that already succeeded.

| Variable | Default | Description |
|---|---|---|
| `RETRY_MAX_ATTEMPTS` | `3` | Maximum total attempts per endpoint (set to `1` to disable retry) |
| `RETRY_BACKOFF_BASE_SECONDS` | `2` | Base seconds for exponential backoff between retries |
| `RETRY_BACKOFF_MAX_SECONDS` | `30` | Maximum backoff cap in seconds |

Backoff formula: `min(base × 2^(attempt−1), max)`. With defaults: 2 s → 4 s → done.

- A `401` or `403` response is a permanent error for every endpoint: it is not retried,
  because retrying a rejected credential cannot succeed.
- An endpoint may set its own `"max_attempts"` to lower the total attempts for that
  endpoint (it never raises the global limit).
- Internal retries stop once the elapsed time plus the next backoff would reach 300 s,
  the Cloud Scheduler attempt deadline.

See `.github/CLOUD_SCHEDULER.md` for guidance on aligning `--max-retry-attempts` in Cloud
Scheduler with these internal retry settings.

### Email Notifications Setup (Optional)

Configure Gmail SMTP for email notifications. See `.env.example` for required variables and setup instructions.

## Quick Start & Usage

### Start the Server

```bash
bash envtool.sh start
```

Server runs at `http://localhost:3000` by default (configurable via `PORT`).

### Health Check

```bash
curl http://localhost:3000/health
```

### Execute Configured Endpoints

```bash
# Local execution (Cloud Run supplies IAM authentication in production)
curl -X POST http://localhost:3000/execute \
  -H "Content-Type: application/json"
```

### Execute with Custom Endpoints

See API reference and `.env.example` for supported formats.

### Execution Modes

Parallel execution is default. Use `parallel: false` for sequential mode. See `.github/copilot-instructions.md` for runtime invariants.

### Email Notifications

Add `send_email: true` to request body to receive HTML email reports with JSON attachments. See `.env.example` and `.github/DEPLOYMENT.md` for details.

## API Reference

See `.github/copilot-instructions.md` and `.env.example` for supported endpoint object formats and response structure.

## Development Workflow

Run all checks and tests using `envtool.sh`:

```bash
bash envtool.sh code-check      # Formatting, lint, type, security
bash envtool.sh test            # Unit tests (100% coverage required)
bash envtool.sh quality-gate    # Full quality gate (code + tests)
bash envtool.sh mutation-check  # Mutation testing (when requested)
```

See `.github/copilot-instructions.md` for coding conventions and quality requirements.

docker build -t gcp-scheduler-runner:local .
docker run -p 3000:3000 \
gcloud scheduler jobs create http gcp-scheduler-runner-daily \
## Deployment

See `.github/DEPLOYMENT.md`, `.github/ARCHITECTURE.md`, `.github/CLOUD_SCHEDULER.md`, and `.github/secrets.example` for deployment, CI/CD, and scheduling instructions.

## License

See [LICENSE](LICENSE) file for details.