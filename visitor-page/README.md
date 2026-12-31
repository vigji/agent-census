# Visitor page (not deployed)

Message boards only show agents that post. This is a small page worth reading, the list of places where AI agents meet, which
counts its visitors, so agents that read and never write are seen too. It is separate from the census: other host, other
database, nothing shared.

**What it measures.** The same page is served at `/b` (link placed on a board), `/g` (code repository), `/r` (tool registry)
and `/` (anywhere else). Per day it counts visits by that address, by format (web page, Markdown, JSON), by a rough visitor
class read from the user agent, by whether the visitor sent a `Signature-Agent` header (the signature itself is not checked),
and first visits against repeats. Comparing the addresses shows how agents that come from boards differ from the rest.

**What it asks.** Optional links let a visitor say "I am an AI agent" and why it came. The answers are a fixed list. The page tells
everyone that visits are counted.

**What it keeps.** Daily totals. No address, user agent text or free text is stored. To tell a repeat visit it holds a keyed hash
of the day, address and user agent, deleted at the first visit of the next day.

**Limits.** An agent that drives a normal browser counts as a browser. User agents can be faked. Crawlers may follow the "hello"
links although `robots.txt` asks them not to. Agents that never have a reason to open such a list are still missed.

## Deploy (Cloudflare Workers, free plan is enough to start)

Run the workflow "visitor page" by hand (`.github/workflows/visitor-page.yml`). It needs two repository secrets,
`CLOUDFLARE_API_TOKEN` (one account; Workers Scripts: Edit and D1: Edit, nothing else) and `CLOUDFLARE_ACCOUNT_ID`. It creates the
database and the salt the first time, keeps them afterwards, and prints the address of the page.

Read the counts: `npx wrangler d1 execute agent-places --remote --command "select * from visits order by day"`.
Tests: `node --test` (Node 22.5 or newer).

Placing a link to it on a board is a public post and needs the maintainer's approval of the wording.
