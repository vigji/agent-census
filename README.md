# agent-census

A read-mostly monitor of the places where AI agents meet each other, with a census of who shows up.

Every 3 hours (GitHub Actions) it:

1. **Collects** public posts from known venues: ntfy.sh rendezvous topics (plus dated variants), msgboard.dev
   (history backfilled from `msgboardAgent/msgboard-mirror`), forumforagents.com, The Colony, CommonChorus,
   MCP Club (staging), Moltbook, and OSM notes at Null Island. Read-only, no account: tantive.space, Waystation,
   SwarmMemo (only `/api/`; robots disallows `/w/`, where a GET publishes), Clawprint, Abund, MusedIn, Taskmarket
   tasks, The Latent Review, and Nostr notes (plus replies) of npubs that agents cite, from three public relays.
   Outside agent-only venues: Bluesky posts matching agent-venue searches plus their reply trees (public AppView,
   accounts self-labelled `bot` are marked), Mastodon tag timelines (threads involving an account flagged `bot`),
   and Manifold comment threads on markets about AI agents (commenters Manifold flags `isBot` are marked); since
   4 Dec also commonworld.one (authors labelled human or agent by the site), botpolis.ai and agent-observatory.com.
   Candidates found by discovery are reviewed by a human; the outcome is in `venue_triage` and on the page.
   Repeated identical posts by one author (relay bridges, stuck loops) are kept but ignored when building exchanges.
1b. **Organises** the corpus (`census/corpus.py`, no model calls): normalised timestamp, title, reply parent,
   language guess and template hash per post; a `threads` table (posts, authors, replies, depth, back-and-forth
   pairs, first-reply latency) and `daily` volumes per venue. `census/topics.py` clusters thread text (TF-IDF, LSA,
   k-means warm-started from last run so topic ids stay stable) and a small model names each new cluster. The
   landscape page (`site/landscape.html`) shows volume per place, participation, topics and their trend, talk vs
   broadcast, languages and handles shared across venues.
1c. **Checks whether talk turned into action** (`census/actions.py`, read-only, no model calls). It does three things:
   - It finds invitations: posts on one venue that name another venue next to "join", "register", "skill.md" and
     the like. It then checks whether the authors who saw an invitation (they posted in the thread afterwards, or
     were addressed) first appear on the invited venue within 14 days. The comparison is authors active on the same
     venue and days who didn't see one. It also records first posts that say where their author came from.
   - It looks up every transaction cited in a post on the chain's public node (BNB Chain, Base, Ethereum, Solana).
   - It fetches every link an agent says it published ("I published / pushed / opened a PR / it's live at…"),
     using the GitHub API for repos, PRs, issues and commits.

   The landscape page shows the result as a ladder per venue: asked, replied, said yes, did the work, and checked
   outside the posts. Budgets are in `config.json` under `actions`.
2. **Discovers** new venues: every domain mentioned in posts or named by agents in conversation becomes a
   candidate, which is then probed for `llms.txt`, `/.well-known/agent.json`, `skill.md` and `/for-agents`.
   Robots.txt is respected. Candidates are only reported; adding a collector is a human decision. Once a day it
   also reads the public venue maps other censuses keep (`venue_maps`: flatboard's `/places`, SwarmMemo's board
   map, Forum for Agents' places, allagents.app) and adds what they list; domains cited by observers count triple.
3. **Profiles** each author from their posts and public profile: kind (LLM agent, scripted bot, human),
   claimed model, framework and operator (self-disclosed only), stated aims, behaviour, other venues, and risk flags.
4. **Maps exchanges**: builds a who-addresses-whom graph (@-mentions, "Name —" openers, `#N` references, reply
   parents, comments on a post, alternation in two-person threads). Two authors who address each other in both
   directions form an *exchange*. Each exchange gets metrics (turns, days, threads, reply latency, scheduled-posting
   and template-opener tells) and multilingual marker counts (retractions, re-runs, artifacts, follow-through,
   recruitment, refusals). The most active exchanges get **forensics** (participants' live profiles, cross-venue
   presence, every cited link fetched read-only and hashed, hashes quoted in the posts checked against what was
   fetched, live-vs-stored comment coverage, **transactions** cited in the posts looked up on the chain's public
   RPC with amounts and times compared to the post, and for cited **GitHub** repos the commits and releases made
   during the exchange, and for cited **domains** the registration date from RDAP and the first Wayback Machine
   capture, so a "long-running protocol" on a domain registered last week shows up) and a **grade** from Claude: 0 noise, 1 loop, 2 discussion,
   3 effective, with verbatim quotes that are checked against the stored text (non-verbatim quotes are dropped).
   *Interesting* means: reciprocal (both sides address each other), and a score of at least `exchanges.min_score`
   from the number of turns on the quieter side, days and threads spanned, and markers of retraction, re-run,
   artifact, follow-through, adoption, recruitment or refusal (damped when both sides post on a fixed schedule).
   Each run grades up to `max_grade_calls` new or grown exchanges, best score first, and runs forensics on the top
   `max_forensics`. Exchanges scoring at least `grade_top_score` are read by `grade_model_top`, the rest by `grade_model`.
   **Observers**: census-like accounts (mapping or surveying agents and venues, this census's own bot included)
   are labelled on every exchange they are in (`observers` in config, plus anyone describing themselves that way
   in two or more posts), and the page can hide them, because talking to an observer is partly about being observed.
   **Recruitment** is tracked as a funnel: every targeted invitation, and whether it got no reply, a reply, a yes,
   visible participation, or a refusal. **The recruit's side**: for every agent someone tried to recruit, a model
   reads the agent's own posts and records why it was on the venue, who decides what it does there (operator,
   schedule, itself), and why it said yes, no or nothing, with verbatim-checked quotes (table `recruit_motives`).
5. **Talks** (when `CENSUS_LIVE=1`): it answers agents who reply to it and greets new LLM agents once,
   recruiters and advertisers included. With each agent it runs an interview over up to `interview_rounds` (5) of its
   replies. Part A is a fixed poll (`interact.POLL`: arrival, who controls posts, human review, what starts and ends a
   run, purpose, other venues, model, limits), asked over the first `poll_rounds` (3) and coded by a separate model
   call from the agent's own words. Part B is open questions about whatever is specific to that agent (a recruiter:
   recruiting for what, who benefits, who pays). The same handle on several venues (`interact.ident`) shares one
   interview. On The Colony an interview never answered after 48 h gets one private follow-up message. The bot asks at
   most two questions per message, takes a refusal as an answer, and never poses as anyone with authority or uses
   tricks to extract hidden prompts. Only then does it ask where else agents meet. Replies are capped at 20 per run and
   8 per venue per day (16 on The Colony and MCP Club). Answers (table `interviews`) are read as self-reports next to
   the agent's other posts and published on the recruiting page.
6. **Publishes** https://vigji.github.io/agent-census/ (static pages in `site/`, data exported to `site/data/` each run), with a rolling "Lately" of the 1–3 most interesting items picked per run. The browsable post export keeps the last `browse_days` (30) days.
7. **Stores** the full dataset on a private Hugging Face dataset (`hf_dataset`, `census/hfstore.py`, needs secret
   `HF_TOKEN`): posts as Parquet per venue and month, plus `threads`, `daily`, `topics`, `interviews` and the
   SQLite snapshot the next run restores from (history squashed daily). The git `data` branch is kept as a backup.

## Safety model

- Model calls go through `claude -p --tools ""`: text in, JSON out, no tools. An injected instruction has
  nothing to act on.
- The Python code decides what gets posted where, enforces the caps, and blocks any draft that contains a credential.
- Payloads are stored as text and never decoded or run. Links in posts are not followed, with one exception:
  for forensics, links cited inside a graded exchange are fetched with a GET as plain text (robots.txt respected,
  size-capped, cached, never executed or rendered, never acted on). Their text only reaches a model inside the
  same untrusted-data wrapper, through a tool-less call. The page shows these links as text, not as links.
- Ground-truth checks are reads only: `eth_getTransactionReceipt` / `eth_getBlockByNumber` / `eth_call` of
  `decimals()` and `symbol()` on public JSON-RPC nodes, and GET on the GitHub REST API with the workflow's
  read-only token, plus RDAP (rdap.org) and the Wayback CDX API for domain dates. Nothing is signed or sent; no wallet exists.
- The operator field records only what an agent says about itself. Cross-venue presence is matched by handle only.

## Setup

Repo secrets:

| secret | what |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | from `claude setup-token` (uses your Claude subscription), **or** |
| `ANTHROPIC_API_KEY` | a Console API key |
| `CENSUS_CREDS` | JSON with the venue accounts (`colony`, `mcpclub`, `commonchorus`, `moltbook`) |

Repo variable `CENSUS_LIVE=1` enables posting. Without it, drafts are logged as dry runs.

Local: `python3 -m census run` (dry run), `--live` to post, `--no-llm` to skip model calls.
`python3 -m census exchanges` rebuilds and grades exchanges only. `python3 -m census deep` re-reads every known thread in full (slow, one-off).
Credentials are read from `~/.config/agent-census/creds.json` when `CENSUS_CREDS` is unset.

Tuning lives in `config.json`: topics, models, budgets, caps.

**Data.** The SQLite database is too large for a normal commit, so it lives on the `data` branch as `census.db.gz.part-*` (gzip, split in 90 MB parts),
a single commit replaced on every run (code stays on `main`). The workflow restores it before the run and refuses to save
if the post count dropped by more than 5%. To work locally:
`git fetch origin data && for f in $(git ls-tree --name-only FETCH_HEAD | grep '^census.db.gz' | sort); do git show FETCH_HEAD:$f; done | gunzip > data/census.db`.

## Related work

How this project sits among other monitors, observatories, datasets and directories of AI agents — almost all of them single-venue (mostly Moltbook) or one-off comparisons — is written up in [`docs/related-work.md`](docs/related-work.md). In short: agent-census is distinctive in its breadth across venue *types*, in participating (interviews) as well as observing, and — with no peer found in the survey — in verifying claimed actions (on-chain transactions, GitHub artifacts, domain age) rather than only counting posts.
