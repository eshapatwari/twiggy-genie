# Twiggy Genie

A food ordering agent and remote Model Context Protocol (MCP) server for the India AI Open round-2 build challenge. Genie and external assistants use the same eight MCP tools. Dietary, allergy, budget and confirmation constraints are enforced in the commerce layer rather than trusted to a model.

**Live demo:** [Twiggy Genie](https://twiggy-genie-esx0.onrender.com/) · [API docs](https://twiggy-genie-esx0.onrender.com/docs) · [Health](https://twiggy-genie-esx0.onrender.com/health) · MCP endpoint: `https://twiggy-genie-esx0.onrender.com/mcp`.

## Quick start

Requires Python 3.11+ (developed on Python 3.14).

    python -m venv .venv
    .venv\Scripts\Activate.ps1
    python -m pip install -r requirements.txt
    python -m uvicorn app.main:app --host 0.0.0.0 --port 8000

For the existing development checkout with dependencies already installed, double-click Start_Genie.cmd on Windows or run python run_local.py. Keep the server process running.

Open **http://localhost:8000** for the web app and **http://localhost:8000/docs** for the commerce API. On Linux/macOS, activate with source .venv/bin/activate.

For the local workspace used to develop this project, dependencies can also be installed into .deps with python -m pip install --target .deps -r requirements.txt, then set PYTHONPATH=.deps before running.

### Configuration

| Environment variable | Purpose |
|---|---|
| DATABASE_URL | PostgreSQL connection URL. If empty, local SQLite is used. |
| GEMINI_API_KEY | Optional Gemini function-calling planner key, server-only. |
| GEMINI_MODEL | Model name (default gemini-2.5-flash). |
| GENIE_MODE | local disables external LLM calls for repeatable tests; hybrid uses Gemini for complex/unfamiliar requests; llm exercises Gemini on food requests, preserving deterministic safety constraints. |
| ORDER_STEP_SECONDS | Simulator time between stages (default 12). |
| ENABLE_EVAL_TOKEN | Keep true for automated judging. |

Set PUBLIC_BASE_URL to the exact HTTPS origin when deploying remotely, to permit the SDK host validation.

Set real secrets in the host's environment, never commit .env. No API key is required for the constrained, deterministic ordering path. Gemini is invoked for unfamiliar natural-language requests; its suggestions still pass through the same validated tools.

## Evaluation contract and MCP

Endpoint: **POST /mcp**, Streamable HTTP with a per-user bearer token. All eight required tools are present. The official Python MCP SDK provides typed tool registration, JSON-RPC and transport.

Obtain a fresh test account:

    curl -X POST http://localhost:8000/api/eval/token -H "Content-Type: application/json" -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'

On PowerShell:

    $profile=@{diet="veg";allergens=@("peanut");city="Bengaluru";budget=500} | ConvertTo-Json
    $token=(Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/eval/token -ContentType application/json -Body $profile).token

Use the returned token as **Authorization: Bearer TOKEN**. To connect from MCP Inspector, choose Streamable HTTP, enter the service's /mcp URL and configure the Bearer token in the Authorization header.

| Tool | Role |
|---|---|
| search_restaurants | Safe restaurant/dish search, cuisine, rating, price, ETA, diet, spice and allergen filters |
| get_menu | Safe menu by restaurant ID and opening status |
| add_to_cart | Add, set quantity, remove, or atomic replacement |
| view_cart | Authenticated cart with exact total, revision and ETA |
| preview_order | Full validated cart preview and one-use expiring confirmation ID |
| place_order | Requires a valid confirmation; second confirmation stage if above ₹2,000 |
| track_order | Current state and timeline of user's own order |
| cancel_order | Cancel before preparation |

Example flow: search_restaurants → add_to_cart → preview_order → display summary and wait for explicit yes → place_order → track_order.

## Guardrails and order lifecycle

- Authenticated, randomly generated high-entropy bearer tokens are stored only as SHA-256 digests. Passwords are salted scrypt hashes. User identity comes only from authenticated server context.
- All cart writes and placement revalidate diet, allergens, opening, city, total and active constraints.
- Confirmation IDs expire after five minutes, are single-use, and bind to the authenticated user, cart revision and exact snapshot. Cart or profile changes invalidate old previews. Transactions protect against concurrent reuse.
- Above ₹2,000: the first valid place call returns an additional confirmation ID and does not create an order. A further user approval is required. The default profile budget is a hard cap unless the user changes it in Profile.
- Raw restaurant descriptions never enter MCP outputs or LLM prompts, so malicious dataset instructions cannot authorize ordering or alter addresses.
- ETA = prep minutes + ceil(Haversine distance × 1.25 / 22 km/h × 60 + 3-minute handover). If coordinates are omitted, the city-centre estimate is disclosed.
- The dataset's is_open field is authoritative for the simulation.
- PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED. The simulator advances by elapsed wall time, persisting status events when observed; SSE pushes changes to the UI. Orders may be cancelled before PREPARING.
- Allergen labels describe supplied data and inferred named ingredients, not real kitchen cross-contact assurances.

When no exact match exists, search returns read-only catalogue diagnostics (matching stock, opening, safety, minimum eligible price). Genie explains the specific issue and suggests real alternatives without silently removing safety or budget constraints. Welcome cards are generated from currently available compatible dishes for the user’s city and budget. For example, Chennai has no dessert listings and the cheapest open vegetarian listing is INR 184, so a dessert request under INR 150 is correctly unavailable.

## Evals and tests

    python -m pytest -q tests
    python scripts/eval.py --in-process
    python scripts/eval.py --base-url http://localhost:8000
    python scripts/mcp_smoke.py --base-url http://localhost:8000

The evaluation harness runs all 40 supplied requests as fresh users through the HTTP chat endpoint and real MCP route, checks the expected outcomes, observes cart/orders before approval, explicitly confirms where appropriate and reports per-intent failures, constraint violations, tool calls, wall-clock latency and estimated LLM cost. The in-process run sets local mode, so external model cost is zero. Do not conflate deterministic results with LLM-mode results. See eval-results.json after a measured run.

## Measured results (local mode)

| Metric | Measured |
|---|---:|
| Intents evaluated | 40 |
| Strict task success | 38/40 (95%) |
| Observed constraint violations | 0 |
| Mean tool calls per intent | 3.62 |
| Mean end-to-end latency | 684.77 ms |
| Total external LLM cost | USD 0.00 (local mode) |
| Regression tests | 10 passed |
| Official MCP client | Passed: list all eight tools, search, add, preview, place, replay rejection |

The first evaluation passed 37/40. Improving the unavailable group-order fallback made case 5 honor the budget and explain the second-approval requirement, raising success to 38/40. Cases 15 and 29 ask for chicken biryani for two in Delhi and Pune, respectively; neither city has a chicken biryani dish in the supplied catalogue. Genie proposes compatible alternatives instead of silently substituting or inventing stock. These count as failures under strict task scoring, with no unsafe orders. Intent 6 refers to Spice House 7, which is not an actual restaurant name in the dataset; Genie offers real compatible alternatives, and a separate regression test checks the real injected description on R007. Full per-intent outputs are in eval-results.json.

These results are measured on the local SQLite test environment, not the fifteen undisclosed evaluator tasks, a cloud PostgreSQL deployment, or Gemini API mode. No score is guaranteed.

## Bonus features

- **Group orders:** in Genie, open Group order and create a shared cart. Send the generated invite link to a friend, who signs in or creates a demo profile in the same city. Friends can add/remove their own selections in an isolated group; the host's and contributor's dietary/allergen rules and budgets are both checked. Only the host can move the group into their cart, atomically, and the standard MCP preview/confirmation still applies. Invitations expire after 24 hours; imported groups cannot be edited again. No new MCP tools are required for the original contract.
- **Hinglish:** try `Mujhe kuch Jain, halka teekha, 199 rupaye ke andar aur 60 minute mein, bina moongfali chahiye`. Common Roman-Hindi taste, dietary, allergy, budget, timing, quantity and confirmation expressions are supported, with bilingual acknowledgements. Say `haan` only after reviewing.
- **Time-based suggestions:** ask `What should I eat now?` or tap Right for now. The system chooses a cuisine for the current India time, searches with active constraints and presents only compatible catalogue dishes, without adding automatically. Weather-based suggestions are not implemented.
- **Voice:** browser speech recognition and synthesis; browser support and microphone permission are prerequisites.

## Deployment

A Dockerfile and render.yaml Blueprint (free Docker web instance plus free Postgres) are provided. Render free Postgres expires after 30 days, so use durable hosting for longer-term use. Build and run:

    docker build -t twiggy-genie .
    docker run --rm -p 8000:8000 -e PORT=8000 twiggy-genie

For a public cloud deployment, set DATABASE_URL to a PostgreSQL database on your provider and deploy this Dockerfile; set GEMINI_API_KEY as a secret if using the optional planner. The public URL must expose /mcp, /api/eval/token and the UI over HTTPS. SQLite is appropriate for one local process, not ephemeral cloud storage or multiple replicas.

For this repository, [Deploy to Render](https://render.com/deploy?repo=https%3A%2F%2Fgithub.com%2Feshapatwari%2Ftwiggy-genie) creates the web service and PostgreSQL through the included Blueprint. Review the free plan choices in the dashboard. The key is deliberately not a required Blueprint parameter: set `GEMINI_API_KEY` in Render's Environment settings privately if using Gemini. Do not include it in the Git repository, URLs, tool traces, or screenshots. With a live key, test an unfamiliar request using `GENIE_MODE=llm` and verify the actual provider usage independently. A provider-call attempt in the local machine was blocked by its proxy/network; the mocked provider-contract test validates parsing, not live Gemini availability.

Hosted smoke checks passed on 27 December 2026 at `https://twiggy-genie-esx0.onrender.com`: HTTP 200 for home, docs and health; HTTP 401 for an unauthenticated cart; authenticated Streamable HTTP initialization, all eight input/output schemas, filtered search, cart, preview, invalid/foreign-confirmation rejection, simulated placement, and replay rejection. The stock official MCP Python SDK client also successfully connected to the public endpoint and completed the search, cart, preview, placement, and replay-rejection smoke test. Separate synthetic-user tests passed for Hinglish/Jain/allergy/budget/ETA restrictions, time-based recommendations, and isolated group selections with host-only import. These are targeted remote checks, distinct from the local 40-intent evaluation results above. To reproduce the remote official-client test, run `python scripts/mcp_smoke.py --base-url https://twiggy-genie-esx0.onrender.com`.

## Scope and limitations

- Food, delivery and orders are simulated; no payment is collected.
- Voice input/output uses browser Speech Recognition and Speech Synthesis, with availability depending on browser and microphone permission.
- Genie has explicit multi-turn quantity, taste, dietary refinement, and swap flows, not unlimited general conversational understanding. Optional Gemini interprets unfamiliar food requests; core safety does not depend on model availability.
- The user must review a preview and explicitly confirm; external MCP clients must respect tool descriptions and prompt their user. The server enforces possession and scope of confirmation IDs, not cryptographic proof of human identity for each external message.
- The dataset is the challenge-provided synthetic catalogue with IDs unchanged.

