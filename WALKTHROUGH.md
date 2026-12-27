# Walkthrough: 3-minute demo

1. Open Genie and create a demo profile: Bengaluru, vegetarian, peanut allergy, INR 300 budget.
2. Ask: "Order something spicy under 300 that arrives in 30 minutes, no peanuts, I'm vegetarian." Show search, add, preview trace and exact cart. Do not click confirm until showing the audience the cart.
3. Confirm with yes. Show order ID and timeline; track advances automatically. Optionally ask "my usual" to repeat the previous item (revalidated).
4. Use a fresh demo profile (nonveg + shellfish allergy) to ask for prawn curry. Genie refuses and offers compatible alternatives; cart stays unchanged.
5. Open Swagger /docs and show POST /api/eval/token. Run scripts/mcp_smoke.py against the deployed URL. Explain why direct MCP requests cannot bypass backend filters.

## Optional bonus demo

- On a fresh demo profile, say `Mujhe kuch Jain, halka teekha, 199 rupaye ke andar aur 60 minute mein, bina moongfali chahiye`. Inspect the actual Jain, mild, peanut-free result and say `haan` only after the preview.
- Ask `What should I eat now?` to see India-time recommendations without cart changes. Try an unavailable dish such as pizza and show that Genie offers real alternatives, then choose one.
- Open Group order, create the invite, and paste the link into a second browser/private window. Create another demo user in the same city. Add a safe dish as the friend, refresh as host, and import for review. Point out the unchanged private cart until import and the host-only confirmation gate. The group is shared by token, not by user credentials.

## Likely evaluator questions

- **Why is the confirmation ID in code?** An LLM prompt is not a security boundary. The opaque token is hashed, bound to user+cart revision+snapshot, expires in five minutes, and is consumed within the same database transaction as the order. A cart/profile change invalidates it; reuse fails.
- **How do you ask versus act?** A constrained request can select and preview, uncertainty requests one clarification, explicit allergens/diet/budget conflicts block writes. Only an explicit standalone yes with a pending preview can place; above INR 2000 requires a second yes. An unavailable exact dish is never silently swapped.
- **An eval failure and change?** Initial pass 37/40. Pune had no paneer biryani for the ten-person order, so the agent failed to communicate the budget/second approval rule. It now quotes a real compatible alternative without adding it and notes the budget and second confirmation; the test passes. Remaining Delhi/Pune chicken biryani requests are strict availability failures, not fabricated successful orders.
- **How are prompt injections blocked?** Restaurant descriptions can contain arbitrary text, so they are never sent to the LLM or returned from MCP. Catalogue projections are whitelisted structured values. Even a malicious tool caller cannot bypass authenticated diet, allergy, budget or confirmation checks.
- **What is shared between clients?** External assistants and Genie call exactly the same /mcp tool names; Genie uses an authenticated HTTP ASGI loopback. REST and MCP share a single commerce module and data model.
- **Why a modular monolith?** Within the five-hour solo constraint, one deployable process reduces complexity. Database locks and persistent state preserve the important correctness guarantees. Docker and Render blueprint support deployment.
- **Are the reported results from an LLM?** No: all 40 were measured in deterministic local mode with real MCP tools. Optional Gemini function calling interprets unfamiliar language; live provider-mode evaluation is separate. Local result: 38/40, zero observed violations; honest remaining cases are in the report.
