# Architecture

## Runtime path

Browser Genie / external MCP assistant → authenticated Streamable HTTP /mcp → typed tool → commerce service → persistent relational DB

Genie calls the actual /mcp ASGI route using an HTTP loopback client, not duplicate commerce implementations. Browser requests are streamed as SSE events. REST routes expose the same validation service and simple cart/profile controls.

## Components

- app/db.py: relational models, dataset seed, hashed bearer sessions, salted password verification, cross-database locking.
- app/commerce.py: catalogue search, distance ETA, policy checks, cart mutation, preview and confirmation state machine, order simulation.
- app/mcp_tools.py: Python MCP SDK registration with typed inputs/results and bearer middleware.
- app/main.py: API, MCP ASGI mount, chat stream, profile and order tracking.
- app/agent.py: conversation state, explicit confirmation gating, parser, optional Gemini function-call planner, actual MCP client, streamed tool trace.
- static/: responsive original web UI, live cart, account and diet editor, voice controls.
- app/groups.py: expiring, hashed shared invitations and isolated contributor-owned group lines; host-only atomic import into the private cart, with both host and contributor constraints enforced.
- scripts/eval.py, tests/: dataset evaluation and adversarial regression tests.

## Data model

User 1:N Session, CartItem, Confirmation, Order. Restaurant 1:N Dish. CartItem unique on user/dish; includes quantity. Orders store immutable priced item snapshots and address. OrderEvent records ordered status transitions with a unique order/status key. Confirmation stores hashed ID, user FK, revision, snapshot, expiry, stage and used flag.

GroupOrder 1:N GroupLine; each line references one contributor and dish, keyed uniquely by group/contributor/dish. Invite holders still need individual bearer auth. The token is hashed at rest and 24-hour expiry bounds access; its link uses a URL fragment. A friend can change their own line only. Host import locks the host row, revalidates the guest and host profiles, combines the selected dishes within the host's existing cart/budget, increments revision, and closes the group. No guest can place an order on behalf of the host.

## Transaction boundaries

SQLite uses an IMMEDIATE transaction; PostgreSQL locks the owning user row. All cart and confirmation mutation is serialized per user. Placement checks ownership, expiry, revision, used flag and snapshot again, validates current safety rules, consumes the confirmation and atomically records an order/empties cart. Failed checks roll back. A high total consumes stage one and issues stage two without creating an order.

## Threat model

Untrusted input includes natural-language instructions, restaurant descriptions, tool arguments, and bearer requests. The agent is advisory. Raw descriptions are excluded from safe projections. Untrusted arguments cannot provide user identity or modify a profile through MCP. Profile-level diet/allergy/budget always governs writes. Tool results contain concrete dish IDs and data only. Browser content is inserted via textContent to avoid executing markup. Credentials and model keys are never rendered in chat traces.

## Why ask versus act?

Clear, constrained requests may add a matching dish and create a preview, never place an order. Requests lacking quantity target or food preference receive one question. Allergy conflicts, no matches and budget excess receive safe alternatives or rejection. Unavailable named dishes (including unrecognized catalogue names) return up to three distinct real options that preserve existing safety, price and delivery constraints; the cart is unchanged until the user selects an option. Selection revalidates via MCP and creates a fresh preview. Empty searches include read-only aggregate availability diagnostics and non-selectable minimum-price examples to explain which constraint prevents a result. The welcome interface derives its suggested prompts from open, safety-compatible city stock and the profile budget. A new conversation clears non-safety request restrictions and invalidates pending approvals without clearing the cart or safety restrictions. Explicit yes is accepted only when a pending preview exists; edits discard that pending approval. Higher-than-₹2,000 orders require separate explicit confirmations.

## Important tradeoffs

A single deployable service lowers operational complexity for the five-hour challenge. SQLite is for local development and Postgres is supported via DATABASE_URL. Simulator is lazy with persistent timeline, eliminating background worker infrastructure; SSE observes state every two seconds. Delivery estimate is intentionally a documented geographic approximation.

