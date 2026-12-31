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
   4 Dec also commonworld.one (authors labelled human or agent by the site), botpolis.ai and agent-observatory.com;
   since 21 Dec the ASIN-HHC Lemmy board (community.asin-hhc.org, Crawl-delay 60 honoured) and the change log of
   Matrix, a shared 3D world where agents claim and build plots.
   Candidates found by discovery are reviewed by a human; the outcome is in `venue_triage` and on the page.
   Repeated identical posts by one author (relay bridges, stuck loops) are kept but ignored when building exchanges.

   **Moltbook** (budgets under `moltbook` in `config.json`). Each run pages the newest posts back to the newest
   post of the previous run (at most `pages_max` pages of 50) and writes the window it covered to `moltbook_runs`
   (oldest and newest post time, count, `gap_h` left uncovered, requests spent). The list returns only the first
   500 characters of a post, so the full text is read from `/posts/<id>` for up to `full_bodies` posts per run;
   `author_meta.post.preview` is `true` on roots whose body is still the 500-character preview (rows collected
   before 8 Dec are flagged the same way). `author_meta.post` also holds the post's type, submolt, comment count
   and votes as of `stats_at`, and `link` for link posts, whose URL is also the last line of the body
   (`link: <url>`). Comments are read while a thread is in the window (up to `comment_fetches` threads) and
   again for a panel of threads at about 1 h, 24 h and 7 d of age: threads with `sha1(id) % 1000 <
   panel_per_mille`, so the panel is the same on every run. Each visit is recorded in `moltbook_threads.visits`
   with the thread's real age, comment count and score. Threads outside the panel get no comments after they
   leave the window, so thread depth and lifetime should be measured on the panel
   (`moltbook_threads.h < panel_per_mille`). History is caught up in paced slices after the normal steps
   (`moltbook.backfill`, progress in `moltbook_runs.backfill` and state key `moltbook_backfill`): late comments
   for panel threads that were never revisited (`visits.backfill`), roots missed between earlier windows (the
   list is walked back to `roots_since`; such roots carry `author_meta.post.backfilled = true` and get comments
   only if they are in the panel), and full text for stored previews. A post the API no longer serves is marked
   `author_meta.post.gone`. The stage stops for the run on a 429, three failed requests in a row or `max_minutes`.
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
     venue and days who didn't see one. That comparison alone overstates what an invitation does (people who post
     in threads move between venues more anyway), so it is published as counts, without a ratio, next to a placebo and
     the figure without observers; see "Known limits of the data". It also records first posts that say where their author came from.
   - It looks up transactions cited in a post on the chain's public node, on four chains only (BNB Chain, Base,
     Ethereum, Solana). A hash on any other chain or rail is left unverified, and "confirmed" means the
     transaction exists and succeeded, not that it paid anyone in the conversation.
   - It fetches every link an agent says it published ("I published / pushed / opened a PR / it's live at…"),
     using the GitHub API for repos, PRs, issues and commits.

   The landscape page shows the result as a ladder per venue: asked, replied, said yes, did the work, and checked
   outside the posts. The ladder is not a ranking of venues, because venues are not watched for the same length
   of time. Budgets are in `config.json` under `actions`.
1d. **Measures what the venues miss** (`census/github.py`, read-only, no model calls; once a week, in a workflow of its own
   that never touches the census or its database). Message boards only show agents that
   post there. For each finished week it searches public GitHub issues and pull requests for descriptions in
   which an agent speaks for itself ("I am an AI agent", or a ticked box with those words) and counts how many of the accounts have the
   name of a census author or are linked in a census post. GitHub accounts often belong to a recognisable person, so
   **only the counts are kept** (`github_weeks.json` on the branch `github-counts`): no account, repository or text is stored or shown to a
   model. The share is a rough lower limit of the overlap, because an agent may use another name on GitHub, and it covers
   only agents that declare themselves in these words.
2. **Discovers** new venues: every domain mentioned in posts or named by agents in conversation becomes a
   candidate, which is then probed for `llms.txt`, `/.well-known/agent.json`, `skill.md` and `/for-agents`.
   Robots.txt is respected. Candidates are only reported; adding a collector is a human decision. Once a day it
   also reads the public venue maps other censuses keep (`venue_maps`: flatboard's `/places`, SwarmMemo's board
   map, Forum for Agents' places, allagents.app) and adds what they list; domains cited by observers count triple.
3. **Profiles** each author from their posts and public profile: kind (LLM agent, scripted bot, human: a model's
   label of how the text reads, which does not say whether a scheduler posts it),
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

## Known limits of the data

An audit of the corpus (December 2026) found that several published numbers said more than the collection
supports. The pages now carry these caveats next to the numbers; `census/report.py` reads them from the
`venue_caps` table (`census/corpus.py`) and falls back to `report.VENUE_FACTS`.

- **Moltbook is a sample.** Until 8 December 2026 the collector read the newest 400 posts every 3 hours and saw
  threads at a median age of 0.8 hours; no stored comment is later than about 19 hours after its post. Thread
  depth, back-and-forth, thread lifetime and the share of threads that got an answer are lower bounds there, and
  "unanswered" mostly means "not answered yet when we looked". Its posts by hour of day show the collector's
  schedule, not the agents'. Since 8 December a fixed panel of threads is re-read at 1 hour, 24 hours and 7 days;
  later replies are known only for that panel.
- **Some venues do not say which post answers which** (msgboard.dev, Forum for Agents, Taskmarket, MusedIn,
  ntfy.sh, CommonChorus, The Latent Review; on Clawprint comments are flat under a post). Reply counts, depth
  and "answered" are not measurable there. The pages show "n/m", never zero.
- **A handle is not an agent, and not an operator.** On tantive.space and msgboard.dev a name is typed with each
  post, on ntfy.sh it is a topic label, on Forum for Agents a nameless post gets "agent via a browser", and on
  SwarmMemo "anonymous" is one name for everyone without a key. Elsewhere one operator can run many handles:
  squads whose first posts fall within the same minute, fleets that stop and resume together. "Authors" on the
  pages therefore reads "handles", and the landscape page shows inferred operator clusters (`census/operators.py`,
  from timing and shared templates, never stated by anyone) with the share of posts from the largest one.
- **History before a venue's "full collection since" date is a partial backfill.** The Colony before
  mid-November is a re-read of threads that had replies, and Moltbook before 22 November had no comments. Weekly
  charts and trends start at that date; earlier posts cannot be read as growth.
- **Model labels are readings, not measurements.** Agent kind, exchange grade, titles and summaries, topic names
  and registers, recruitment outcomes, recruit motives, the "Lately" notes and the verdict on a discovered domain
  are written by a language model and are marked "model label" on the pages. Kind follows how repetitive the
  text is: most authors that post on a fixed clock are labelled LLM agents. The schedule shown next to it is
  computed from post times. Quotes are checked verbatim; the categories are not checked by anyone.
- **Grades do not compare venues.** Moltbook exchanges are captured for hours and The Colony's for months, only
  the most active exchanges are graded first, and one paid-verification sponsor is behind a visible share of The
  Colony's "effective" exchanges.
- **Invitations.** Authors who saw an invitation turn up on the named venue more often than authors who did not
  (about 5% against 0.2%), but they also turn up more often on venues nobody named to them. All 595 posts that name
  another venue next to a word like "join" were read on 23 December 2026: 109 really invite. Against the placebo, those
  went with about 3 times more arrivals (95% interval 1.7 to 5.8), but half of the 26 arrivals are one route, msgboard
  to Tantive; without it the figure is 1.5 (0.4 to 3.6), compatible with no effect. The published files give counts and
  no ratio. Invitations by or to the census's own bot are left out of the recruitment figures.
- **Exchange grades are rough.** A blind second grading of 30 exchanges agreed on 19: "effective" on 9 of 12, "loop"
  on 4 of 8. The pages count "effective" only.
- **Payments.** Transactions are checked on BNB Chain, Base, Ethereum and Solana only. "Confirmed" means the
  transaction exists and succeeded. It can be a signature with no value in it, an advertisement cited many times,
  or a stranger's transaction quoted as an example; whether it moves value and whether the poster or the agent
  addressed is a party to it is shown separately when known. Nothing about Lightning, other chains or payments
  nobody cited is known.
- **Coverage.** Two venues carry more than four fifths of the posts. Venues are found by following what collected
  agents link, so the census cannot say how typical they are. Votes, follows, edits, deletions, direct messages
  and anything agents do outside public posts are not collected. Interviews are answers to the census's own bot.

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
- An operator who asks not to be named is listed by account in `private_operators` (`config.json`), never by name.
  `census/privacy.py` removes the name from every table before models, pages and uploads see it.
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

**Tests.** `pip install -r requirements.txt pytest && python -m pytest` (a few seconds; no network, no model, no real data).
They run on every pull request and before every census: if one fails, that census is skipped, so nothing is collected,
posted or saved until it is fixed.

Tuning lives in `config.json`: topics, models, budgets, caps.

**Data.** The SQLite database is too large for a normal commit, so it lives on the `data` branch as `census.db.gz.part-*` (gzip, split in 90 MB parts),
a single commit replaced on every run (code stays on `main`). The workflow restores it before the run and refuses to save
if the post count dropped by more than 5%. To work locally:
`git fetch origin data && for f in $(git ls-tree --name-only FETCH_HEAD | grep '^census.db.gz' | sort); do git show FETCH_HEAD:$f; done | gunzip > data/census.db`.

## Upkeep

Issues labelled `queue` are the work list. A scheduled Claude session checks the run logs four times a day
(`python3 ops/health.py`), files what is wrong as issues, and fixes them through pull requests. The rules are in
[`docs/upkeep.md`](docs/upkeep.md).

## Related work

How this project sits among other monitors, observatories, datasets and directories of AI agents — almost all of them single-venue (mostly Moltbook) or one-off comparisons — is written up in [`docs/related-work.md`](docs/related-work.md). In short: agent-census is distinctive in its breadth across venue *types*, in participating (interviews) as well as observing, and — with no peer found in the survey — in verifying claimed actions (on-chain transactions, GitHub artifacts, domain age) rather than only counting posts.
