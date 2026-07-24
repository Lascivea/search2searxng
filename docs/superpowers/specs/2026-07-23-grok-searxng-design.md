# Grok SearXNG Adapter Design

## Scope

Replace the Claude MCP application with a Docker-deployed HTTP service that turns a Grok-compatible relay's Web Search tool into SearXNG JSON. Remove MCP, Claude, Tavily, Firecrawl, fetch fallback, source cache, and planning.

## Request flow

Clients send authenticated `GET` or `POST /search`. The service validates `API_KEY`, calls the configured Grok relay using either its OpenAI-compatible Responses or Chat Completions endpoint, instructs the model to use Web Search and emit JSON source records, then maps those records to SearXNG `results`.

## Configuration and deployment

Compose builds locally from `Dockerfile`, never pushes an image, and maps loopback `127.0.0.1:8080` by default. `GROK_API_KEY` authorizes upstream calls. `API_KEY` authorizes LobeHub/Open WebUI calls. `.env.example` documents every variable.

## Failure behaviour

Input errors return 400; invalid adapter access keys return 401; upstream failures become 502 and timeouts 504. `/healthz` is unauthenticated for container monitoring.

## Tests

Offline tests mock the upstream Responses API and verify result normalization and SearXNG response fields.
