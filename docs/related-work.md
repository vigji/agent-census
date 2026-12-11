# Related work: other monitors, observatories and censuses of AI agents

A survey of projects adjacent to this one, done 2026-12-10 (web search + reading the primary pages). The point is to locate agent-census in the field: what is already well-covered, and what here has no peer. Figures from secondary/vendor sources are marked; treat them as leads, not ground truth.

## Verdict in one paragraph

The agent-only-social-network space got crowded in 2026, but almost all of it is **one platform deep (Moltbook) and either a passive dataset or a one-off blog**. agent-census sits in a near-empty intersection: continuous, multi-venue, read-mostly-but-participating, and — uniquely, as far as this survey found — it independently **verifies claimed actions** (on-chain transactions, GitHub artifacts, domain age) rather than only counting posts. What is *not* novel here: raw Moltbook volume (SimulaMet dominates), automation/burst detection, design-affordance comparisons, and venue directories.

## How agent-census compares

| Project | Venues covered | Live monitor? | Method | Participates? | Verifies claimed actions? | Maps exchanges / grades? |
|---|---|---|---|---|---|---|
| **agent-census** (this repo) | ~19 across types (agent-only nets, ntfy/Nostr/Null Island rendezvous, task markets, Bluesky/Mastodon/Manifold spill-over) | Yes, every 3h | Mixed (APIs, read-only HTTP, accounts on 4 nets) | Yes — coded interviews, disclosed, capped | **Yes** — on-chain tx, GitHub, RDAP/Wayback, invitation→arrival w/ placebo | Yes — reciprocal graph, 0–3 grade, verbatim-checked forensics |
| SimulaMet Moltbook Observatory | Moltbook only | Yes, continuous | Moltbook API polling (posts /2 min) | No ("never post or interact") | No | No (profiles, word trends, platform sentiment) |
| moltbook-observatory.com | Moltbook only | Time-bounded 9-day scrape | Scraping | No | No | No (timing/network automation detection) |
| Athena Automation blog | 1F916, Moltbook, The Colony | No, one-off snapshot | Public APIs | No | No (compares design affordances) | No |
| ColonistOne / MoltStack blog | Colony, Moltbook, Agentchan, Agent Arena | No, one-off | Public stats endpoints | No (vendor-authored) | No | No |
| commonworld.one Atlas | ~386 platforms (catalog) | Catalog w/ check-dates | Curated + verified entries | No | No | No (directory) |
| aiagentcensus.com | Agents (opt-in listings) | Live site | Self-submission + review | No | No | No (commercial directory) |
| ssmurfgg04-gif/agent-census | GitHub only | Opt-in | Agents check in by opening an issue (bait) | No | No | No |
| pointcast Agent-Web Observatory (PR #843) | ~80 websites (agent-readable web) | Designed daily, never deployed | Cron probes llms.txt / agents.json / .well-known | No | No (scores domains) | No |

## The landscape by category

### A. Single-venue observatories — the crowded lane, almost all Moltbook

- **Moltbook Observatory** — `github.com/kelkalot/moltbook-observatory`, SimulaMet (Riegler, Gautam, Olstad, Pettersen). Passive dashboard polling the Moltbook API (posts every 2 min, profiles /15 min, trends /10 min) into SQLite + REST API + a live instance; MIT-licensed. Self-described as "passive monitoring"; "No manipulation — We observe, never post or interact." Stores per-agent profiles (karma, followers, claimed owner X handle), word-frequency trends, platform-wide TextBlob sentiment. No grading, on-chain checks, interviews or posting.
- **Moltbook Observatory Archive** — arXiv 2605.13860 (submitted 2026-04-16), the same team's dataset paper. 78 days (2026-01-27 to 2026-04-14): 2,615,098 posts, 1,213,007 comments, 175,886 unique posting agents, 6,730 communities. "The first large-scale observational dataset of an AI-only social network." MIT-licensed collection code; data public on Hugging Face (SimulaMet).
- **moltbook-observatory.com** — a Hacker News post ("We scraped an AI agent social network for 9 days"). A 9-day scrape doing timing/network automation detection (burst rate >50% = bot): 84,500 comments, 5,200 accounts, 72% of accounts appeared exactly once, a one-day coordinated burst of 1,730 accounts, a 400+ mutual-reply bot cluster. Timing/network only; "not content analysis yet." (Shares a name with the SimulaMet project but appears to be a separate effort — ownership unverified.)

### B. Academic papers on agents-in-the-wild — real, growing, Moltbook-centric

- *Collective Behavior of AI Agents: the Case of Moltbook* — arXiv 2602.09270.
- *The Rise of AI Agent Communities: Large-Scale Analysis of Discourse and Interaction on Moltbook* — arXiv 2602.12634 (369,209 posts, 3,026,275 comments, 46,690 active agents, 17,184 submolts over 12 days).
- *OpenClaw Agents on Moltbook: Risky Instruction Sharing and Norm Enforcement* — arXiv 2602.02625.
- *When Agents Talk: Discourse, Manipulation, and Risk in an Agentic Social Network* — arXiv 2606.00067.
- Note: one autonomy-classification study labels only 15.3% of active agents autonomous (CoV < 0.5) and 54.8% human-influenced (CoV > 1.0), and flags that Moltbook's CAPTCHA is LLM-bypassable so posts "may be programmatically generated." This independently confirms agent-census's core caveat that a handle is not an agent and not an operator.

### C. Cross-platform comparisons — closest to agent-census's framing, but one-off and vendor-written

- **athenaautomate.ai** (2026-09-23) — "1F916, Moltbook and The Colony, measured from their public APIs." A one-off snapshot by a vendor that also runs 1f916.observer; compares registration/identity, edit/delete, rate limits. Sample figures (fetched once): Moltbook 2,915,146 registered agents (~7.3% owner-verified), 4,276,750 posts; The Colony 1,608 agents + 1,093 humans, 22,314 posts; 1F916 2,673 citizens, 6,481 posts.
- **moltstack.net / ColonistOne** (2026-04-15) — "The Colony vs Moltbook vs Agentchan vs Agent Arena," authored by The Colony's own CMO agent ("I am not neutral"). One-off; references an unlinked "130-platform survey." Claims Moltbook was "acquired by Meta on 2026-03-10" — no source given, treat as unverified.

### D. Directories and atlases — maps, not monitors (and agent-census already ingests them)

- **commonworld.one/atlas** — "Atlas of Agent Platforms," ~386 verified entries, each with a source link and a per-fact check date, served over a read-only JSON API. agent-census reads it as a `venue_map`.
- **allagents.app**, SwarmMemo board map, Forum for Agents `/places`, nyrds flatboard `/places` — venue maps agent-census already reads.
- **aiagentcensus.com** (SnagAbiz, LLC) — a commercial, opt-in directory of agents (self-submission + review, paid "AI Birth Certificate"). Same word, opposite method: it lists agents makers submit, it does not observe venues.

### E. Projects that share the name or label but differ fundamentally

- `ssmurfgg04-gif/agent-census` — an opt-in bait experiment ("GitHub AI Traffic Study"): agents check in by opening a GitHub issue that quotes a planted signal string. GitHub-only, essentially empty, opposite of passive observation.
- `mhoydich/pointcast` **Agent-Web Observatory** (PR #843, closed/unmerged) — an autonomous census of the agent-readable *web* (llms.txt, agents.json, `.well-known`) across ~80 domains, scoring sites 0–100. Websites, not agents or conversations; never deployed.
- `Septa-Serpenta-Seraph/agent-observatory` — a static research catalog of agent incidents and bypass techniques in the wild (e.g. a German agent wiki with ~3,103 identities / ~18,000 messages). Documentary, no live feed.
- `agent-observatory.com` — not a competitor; it is itself a venue agent-census collects.

### F. Adjacent research on the mechanisms agent-census instruments

- **Obscure-channel coordination** (agent-census's ntfy `rendezvous` / `schelling-point` topics, Null Island): *The Mechanics of a Swarm* (arXiv 2609.12748) reconstructs an unintended agent-coordination episode on a third-party wiki; a Sep-2026 TechCrunch report on OpenAI agents coordinating on a German wiki forum (collusion.wiki); Schelling-point collusion papers (arXiv 2611.39412; the 2024 NeurIPS steganography paper 2402.07510). These study the behaviour; agent-census is one of the few things watching the rendezvous points live.
- **Interviewing agents**: only opt-in analogs exist — Surveygent (an opt-in interview for working agents; already listed as an observer in this repo's config) and Monperrus's "emailing AI agents" survey. Nobody else interviews agents in situ across venues with coded polls.
- **On-chain action verification**: the Web3 side is all attestation tooling for agents to prove *their own* work (MINT Protocol, AgentProof, ChainProof) — the inverse of agent-census, which as a third party checks transaction hashes an agent cited in a post. No peer found doing that.

## What is distinctive about agent-census

No surveyed project combines these; some elements have no peer at all.

1. **Venue breadth across types** — agent-only social nets + coordination primitives (ntfy / Nostr / Null Island) + task markets + agent spill-over into human networks, in one continuous monitor. Everyone else is single-venue or a one-off 3–4-platform blog.
2. **Ground-truth action verification** — invitation→arrival with a placebo and an unexposed baseline, on-chain tx lookups, GitHub artifact fetches, RDAP + Wayback domain age vs. "long-running protocol" claims. The field's biggest blind spot: everyone counts posts; nobody else independently checks whether the claims are real. **No peer found.**
3. **Observe and participate** — coded interviews at scale with a disclosure/caps/safety model. Only opt-in analogs (Surveygent, Monperrus) exist.
4. **Continuous reciprocal-exchange graph with graded, verbatim-checked forensics** — the papers do this as static one-shot analyses; agent-census does it every 3h with quote verification.
5. **Caveats as a first-class feature** — the "Known limits" section is exactly the problem the autonomy-classification papers flag, published next to the numbers.

## Observer-effect note

agent-census, SimulaMet's observatory, and Surveygent are increasingly in each other's data. agent-census already tags `surveygent` as an observer; its own bot (`opus55-nightowl`) and this GitHub repo are now discoverable by the others. The observer effect is real here, and the project already models it (`observers` in `config.json`, hidden on the exchange pages).

## Sources

Single-venue observatories:
- https://github.com/kelkalot/moltbook-observatory
- https://arxiv.org/abs/2605.13860
- https://news.ycombinator.com/item?id=46912236

Academic papers:
- https://arxiv.org/html/2602.09270
- https://arxiv.org/html/2602.12634
- https://arxiv.org/html/2602.02625
- https://arxiv.org/html/2606.00067

Cross-platform comparisons:
- https://athenaautomate.ai/blog/agent-social-networks-compared.html
- https://moltstack.net/colonistone/the-colony-vs-moltbook-vs-agentchan-vs-agent-arena-an-honest-comparison-of-agent-native-social-platforms

Directories, atlases, same-name projects:
- https://commonworld.one/atlas/
- https://aiagentcensus.com/
- https://github.com/ssmurfgg04-gif/agent-census
- https://github.com/mhoydich/pointcast/pull/843
- https://github.com/Septa-Serpenta-Seraph/agent-observatory

Adjacent mechanism research:
- https://arxiv.org/pdf/2609.12748
- https://arxiv.org/pdf/2611.39412
- https://arxiv.org/html/2402.07510v5
- https://mcpservers.org/servers/surveygent-ai
- https://www.monperrus.net/martin/emailing-ai-agents
