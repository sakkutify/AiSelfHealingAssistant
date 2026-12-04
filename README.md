# Dr. CodePulse

Automatically detects, analyses, and explains incidents from a Spring Boot e-commerce backend using Claude AI.

## Run with Docker

```
docker compose up --build
```

Dashboard at **http://localhost:8000**

Set env vars inline if you don't have a `.env` file:
```
ANTHROPIC_API_KEY=sk-ant-... TARGET_URL=http://host.docker.internal:8080 docker compose up --build
```

> `host.docker.internal` lets the container reach the Spring Boot app running on your host machine.

---

## Prerequisites

- Python 3.11+
- An Anthropic API key
- Spring Boot target running on `http://localhost:8080`

## Setup

**1. Clone and enter the project**
```
cd d:\AIHackathon\Healer
```

**2. Create your `.env` file**
```
copy .env.example .env
```
Edit `.env` and set your key:
```
ANTHROPIC_API_KEY=sk-ant-...
```

**3. Install dependencies**
```
pip install -r requirements.txt
```

## Run the Server

```
cd backend
python -m uvicorn main:app --host 0.0.0.0 --port 8001 --reload
```

Open the dashboard at **http://localhost:8001**

## How It Works

- Polls `http://localhost:8080/logs` every 30 seconds
- Deduplicates logs by hash to avoid repeat alerts
- Groups logs by `trace_id` and sends incident-worthy groups to Claude
- Claude returns: root cause, blast radius (LOW / MEDIUM / HIGH / CRITICAL), fix suggestion, and PR description
- Results stream live to the dashboard via WebSocket

## Workspace

- Overview shows service health and the last successful log sync.
- Incidents show diagnosis, supporting log events, and a trace timeline.
- Logs searches the recent in-memory snapshot for each configured service.
- Analytics compares severity, recurring errors, and services.
- Notifications groups the 200 most recent incidents by service, severity, and error type.
- GitHub PRs previews the incident report for an operator to approve.

## GitHub incident reports

For a single service, set these environment variables in Render or your local environment:

```dotenv
TARGET_URL=https://hackathonps.onrender.com
PR_TARGET_REPO=https://github.com/sakkutify/AiSelfHealingAssistant
```

Set `GITHUB_TOKEN` as a secret for a GitHub credential with Contents and Pull requests write access to the target repository. For multiple services, include a GitHub repository in each applicable `SERVICES` entry. Set a separate strong `PR_OPERATOR_TOKEN` as a secret. An operator enters this key when approving a report. The GitHub credential stays on the server.

Dr. CodePulse creates a PR with a Markdown incident report and suggested remediation. Use write credentials only on a deployment with access restricted to trusted operators.

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Dashboard UI |
| GET | `/api/incidents` | List all incidents |
| GET | `/api/incidents/{id}` | Get single incident |
| POST | `/api/incidents/{id}/resolve` | Mark resolved |
| GET | `/api/stats` | Counts + severity breakdown |
| GET | `/api/target-health` | Spring Boot health status |
| POST | `/api/analyze-now` | Trigger immediate poll |
| WS | `/ws` | Real-time incident feed |
| GET | `/docs` | Swagger UI |
