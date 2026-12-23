# Deal Scout

Cameron's deal finder. He saves a search for an item (a Triumph Daytona 675R, the skis on his fair-price list), and two collectors scan classified sites across the US, read every ad, check that the ad is real and the price current, and only call something a deal when it is clearly under market. Deals arrive by email; everything shows on the page.

- Page: https://cbelknap980.github.io/DealScout/
- Data: a separate private repo (`cbelknap980/dealscout-data`). This repo holds code only: no listings, searches, email addresses or tokens.

## How it fits together

| Part | Where | What it does |
|---|---|---|
| Page | `index.html`, `js/github-db.js` | GitHub Pages site. Reads the data repo with a fine-grained GitHub token pasted once per device; re-scores every listing in the browser; writes only `searches.json`, `pasted.json` and `status.json`. Over each search's listings, a "What we're looking for" box sums up its quiver slot, models, sizes, deal prices and reasons, from the search's settings and the fair-price list. The Searches tab turns each search on or off and sets how often it runs, and shows each collector's last run; a line under the header on every tab says when each collector last ran. |
| Cloud collector | `collectors/cloud.md` | Scheduled Claude task; fires at 12:06 and 6:06 am/pm MT and works only the searches that are on and due (an every-day search runs at 6:06 pm). Reads cloud-readable sites with web fetch, makes site plans, reads each ad, marks deal-priced ads for a photo check. Never emails. |
| PC collector | `collectors/pc.md` | Scheduled Claude task, once daily at 8:36 pm MT, with Cameron's PC linked, for the searches that are on and due. Reads Facebook Marketplace, Cycle Trader, eBay, nationwide Craigslist and Powder7 in the Claude app's browser, reviews the photos of every deal-priced ad (for skis, also the pair's condition and the model years its graphic was sold in), sends deal emails. |
| Data helper | `tools/ds.py` | The only way collectors read and change the data. Records each change and, on push, replays them onto the newest copy if the other collector pushed first. `ds.py due` lists the searches due this run; `ds.py beat` checks the collector in at the end of every run, even one with nothing due. For the fair-price ski searches it matches every listing to a row of the list and stamps the fair price on it; `ds.py match "<title>"` says which search and row a result card lands in. Python 3 standard library only. |
| Run now | `tools/run_now.py`, `dealscout-data/.github/workflows/run-now.yml` | Starts both collectors when Cameron taps Run now on the page. The data repo's workflow runs on each saved request and each collector check-in, asks `ds.py starts` which collectors an open request should start, and starts the cloud collector through its scheduled task's API trigger (repo secret `CLOUD_START_KEY`; without it, the next scheduled cloud run answers the request). The PC collector's task has no such trigger, so the cloud run starts it (`collectors/cloud.md`, START THE PC). A request starts each collector once. What came of it is in `heartbeat.json` (`cloudStart`, `pcStart`) and on the page. |
| Rules | `dealscout-data/rules.json` | Thresholds, check rules and wording, and the item kinds (Vehicle, Skis, Something else) with each kind's fields and filters, and the boot and binding table for the Boot & binding check, read by both collectors and the page. Change a rule there, once. |
| Fair-price list | `dealscout-data/fair-prices.json` | Cameron's fair used prices for the skis he wants: one row per model and model-year group, with lengths, search keywords and the words that mark a sibling model. A search with `priceList` (Powder, Carvers, Playful) takes its models and prices from it. Imported from his CSV by a build chat with `ds.py prices import`; collectors and the page only read it. |
| Year guide | `dealscout-data/ski-graphics.json` | Which topsheet graphic goes with which model year for every model on the fair-price list, with product photo links. The PC collector compares a potential deal's photos with it (`ds.py graphics <listing id>`). Only a build chat changes it; `ds.py prices import --dry` names any model on a new list that it doesn't cover yet. |
| Map | `architecture.json` | The page's "How it works" tab, searchable. |
| Geo | `geo.json` | ZIP and city coordinates for distances from home. |

Each scheduled task's prompt only says to clone both repos and follow its file in `collectors/`, so a change to how a collector works is a commit here.

## Run it locally

The page is static. From this folder:

```
python3 -m http.server 8000
```

Open http://localhost:8000 and paste a GitHub token when asked (fine-grained, repository access: only `dealscout-data`, permission Contents: read and write). Without access to the data repo the page shows the token screen and nothing else.

To use the data helper against a local clone of the data repo:

```
python3 tools/ds.py --data ../dealscout-data summary
python3 tools/ds.py --data ../dealscout-data score powder
python3 tools/ds.py --data ../dealscout-data prices
python3 tools/ds.py --data ../dealscout-data match "Line Blade 176 w/ Marker Griffon"
```

`ds.py specs [<searchId>]` re-reads ski specs (brand, model, length, underfoot, bindings) from stored titles and notes, without touching what a collector recorded. `ds.py boot` prints the binding table and redoes the Boot & binding check on every ski listing; run it after `bootCheck` changes.

`ds.py prices` prints the fair-price list by search with the combined search queries, `ds.py match` is a dry run for one title (or `match -` for a list of titles on standard input) and changes nothing, and `ds.py prices import <csv> [--dry]` replaces the list from Cameron's CSV: it lists every price change, refuses a file with a missing column, price, model year or length, and re-prices the stored listings. Only a build chat runs the import.

## Run now from the chat

When Cameron writes "run now" in the Deal Scout project, a project thread does this from a fresh clone of both repos, with no `.ds-collector` file. His message is the go-ahead for that one start.

1. `ds.py runnow` marks every search that is on, the same as tapping Run now on each (`ds.py runnow <searchId>` for the ones he names), and prints which collectors to start. Then `ds.py commit "Run now asked in chat"`, before starting anything, because a run reads the data when it begins.
2. If pc says START, start the scheduled task "Deal Scout: PC collector" once, then record it with `ds.py started pc ok` or `ds.py started pc failed "<why>"` and commit. Recording it is what keeps the cloud run from starting the PC a second time.
3. If cloud says START, start the scheduled task "Deal Scout: cloud collector" once.

A "no" line says why. Pass that on to Cameron, with the time the search opens again when a collector ran it under 3 hours ago.

## History

- v2.18 (Dec 23, 2026): the Boot & binding check. Every ski listing with bindings is compared with Cameron's boot and a table of how far each binding's heel moves (both in the data repo's `rules.json`, `bootCheck`) and shows Fits, Heel remount likely, Remount or Unknown, with why, on the page and in the deal, watched and worth-an-offer emails. Heel remount likely and Remount add $75 to the cost before the deal test. Unknown adds nothing, never holds a deal back, and gives the question to send the seller. ds.py reads the mounted sole length, boot size, brake width and extra holes from the title, the note and what the collectors send, and `ds.py boot` re-checks every ski listing. It replaces the binding note in the ski searches' check instructions (rules v1.21).
- v2.17 (Dec 23, 2026): condition and year from the photos, for potential deals in the ski searches. The PC's photo check rates each pair Like new, Good, Worn or Damaged with what it saw on each part and which parts the photos don't show; a pair with serious damage (a gouge into the core, a cracked edge, layers separating, a bent ski) stays in the app but is never a deal or emailed as one. The topsheets are compared with a new year guide (`ski-graphics.json`, `ds.py graphics`), and "2024 or 2025" counts as settled when both years have the same fair price. One line on the app and in deal emails says both (rules v1.20).
- v2.16.1 (Dec 23, 2026): writing "run now" in the chat works without tapping the button first (`ds.py runnow`), and the page says what a tap does without a start key: the next cloud run picks it up and then starts the PC run. Cameron chose the chat over saving the key.
- v2.16 (Dec 23, 2026): With a start key saved in the data repo, Run now starts the cloud run within a couple of minutes, and the cloud run starts the PC run (Facebook Marketplace, eBay, Powder7), instead of both waiting for their next scheduled times. The line under the search says how each start went. The scheduled run times are unchanged (rules v1.19).
- v2.10 (Dec 17, 2026): Run now. Each search that is on has a Run now button on the Searches tab. It saves a request (`runRequest`, a time) on the search, and ds.py counts that search as due at each collector's next run whatever its schedule, at most once every 3 hours per collector and for 24 hours (rules v1.12, `schedule.runNow`). The page shows when the cloud will pick the request up and offers Cancel until then; the run record that answers it is marked `runNow`. The page can't start a collector, so a run sooner than the next scheduled one is started from the Deal Scout chat. A run with an open request is never treated as a repeat start.
- v2.10.1 (Dec 17, 2026): Facebook reads every list keyword on every PC run. Table searches (Powder, Carvers, Playful) used to get at most 3 Facebook keyword searches per search a run, which on the first run went to three spellings of one ski and left four models unsearched. Now each PC run searches Facebook once for every "search by" keyword of every due table search (rules v1.13). No page change.
- v2.11 (Dec 17, 2026): model year on listings. A listing's title on Listings and in the deal strip now starts with its model year when the collector recorded one and the title doesn't already say it (ski titles never did). Listings with no year recorded are unchanged; on list searches they keep the "year unknown" pill. Page only.
- v2.12 (Dec 17, 2026): changes from a look at similar tools (Swoopa, CarGurus, Keepa, SearchTempest, eBay saved searches, Slickdeals). Price rating on every priced listing (Deal price, Close, Fair, High, Overpriced; bands in rules.json `rating`) with the asking price that would make it a deal, and the math on tap; a New tag and counts for listings found since your last visit, with Mark all seen; the listing's picture on each row and a Photos view; days listed (the ad's `postedAt` when a collector read it) with Newest listed and Listed longest sorts, and a price history timeline; a contact tracker on Contacted (follow-up two days out, Follow-up due link and filter, Replied, No reply, Bought, Dead, a note; saved in `status.json`); Compare for 2 to 4 listings side by side; a market check under each fair-price list (current asks and gone listings per version, last 60 days); home-screen install (`manifest.webmanifest`, `icons/`). Fix: saving a search with Facebook centers now sets `fbRadiusKm` from `radiusMi` (the ski searches had stayed at 150 mi on Facebook after their radius went to 25 mi). Collectors send `cardPhoto` and `postedAt` (rules v1.14); ds.py keeps the earliest `postedAt`. Two more emails from the PC run: news on watched listings (a price drop, the target price set on the row, the ad gone; `ds.py queue <id> watched`, `ds.py watchsent`) and a Sunday worth-an-offer list of Close listings near you for searches with `offerEmail` on (`ds.py queue <id> offers`).
- v2.12.1 (Dec 17, 2026): sold listings stay off the list. Eleven sold SidelineSwap pairs had reached the list because sold SidelineSwap pages still say "Quantity 1 available" and show a delivery estimate, and a collector took that as live. Every `ds.py upsert` of an ad a collector opened (lastChecked or verified true) now carries `live`, the buy or contact control quoted from the ad (Buy Now, Make Offer, Add to Cart, Buy It Now, reply, Message...). ds.py checks it against rules.json `liveCheck` (rules v1.15): no sold or gone sign, not only a quantity, delivery, shipping or pay-later line, not a stored copy, and on a strict site one of its listed controls; a failing batch stores nothing. `ds.py signs [site]` prints each site's signs; listings keep the sign as `liveSign` and `liveAt`. Both collectors' instructions have a LIVE TEST section. No page change.
- v2.9 (Dec 16, 2026): ski searches from Cameron's fair-price list. Three searches (Powder, Carvers, Playful) take their models, versions, lengths and fair used prices from `fair-prices.json` in the data repo, imported from his CSV. ds.py matches each listing to a row (keywords as whole phrases, sibling-model and rental-build exclusions, length, model year, including titles like "Line Blade 176" and "MY26") and stamps the fair price; a pair that fits no row goes to Outside search. A ski whose model year isn't known is priced as the older version and shown as year unknown, and the PC photo check settles the year before it can be a deal. Collectors search by the list's keywords with one combined read per site, eBay inside its Skis category, and record a live comp on deal-priced listings; a comp more than 20% from the list's price is flagged. The page shows the list under each search on Searches. The old Used skis listings moved to `archive/` in the data repo (rules v1.11).
- v2.8.1 (Nov 26, 2026): a collector that has never checked in counts its scheduled runs since check-ins went live (Nov 25, 12 pm MT) as missed, instead of showing "hasn't checked in yet" forever. The PC's first run after v2.8 didn't happen because the PC wasn't connected.
- v2.8 (Nov 25, 2026): collector check-ins. Every collector run ends with `ds.py beat`, which writes the collector's last run and result to `heartbeat.json` in the data repo, even when nothing was due, and a save partway through a run checks in as running. The page shows a line under the header on every tab ("Cloud ran 3 h ago, nothing due · PC ran 13 h ago, nothing due") and a Collector runs block on Searches, and flags a scheduled run with no check-in 3 hours later as missed (rules v1.10).
- v2.6 (Nov 20, 2026): item kinds. Each search is a Vehicle, Skis or Something else search, and the kind sets the editor fields, the sidebar filters and what the collectors record. Ski searches filter and limit by brand, model, length, underfoot and bindings, rank pickup listings ahead of ship-in ones, and price ship-in skis with no shipping shown at a $40 estimate (rules v1.7).
- v2.5 (Nov 20, 2026): a search's own limits from Edit search (year range, max miles, price ceiling, ship rule) decide which listings are in it. Listings outside them never count as deals, leave the open list for Status: Outside search, and year and miles keep them out of the median; the sidebar filters only narrow inside the limits (rules v1.6).
- v2.4 (Nov 20, 2026): a listing nothing has shown for 7 days, while its site was read fine, counts as probably gone and leaves the open list (rules v1.5).
- v2.3 (Nov 20, 2026): bug-fix batch from the Nov 19 bug hunt. Sites judges each site per search, a block pause counts blocks only and ds.py sets it, ds.py replays safely after a push race, the search editor saves any number, and phone fields no longer zoom.
- v2.2 (Nov 19, 2026): Listings is the home page, with filters, chips and Watch, Contacted and Pass on each row.
- v2.1 (Nov 19, 2026): page fixes plus refresh and photo-check work queues in ds.py.
- v2.0 (Nov 18, 2026): moved from a claude.ai artifact to GitHub Pages plus a private data repo; photo checks moved to the PC; no paid services.
- v1.0 to v1.3 (Oct 31 to Nov 2, 2026): claude.ai artifact with its own database.

The full spec, with the change log and design decisions, is the "Deal Scout: App Spec" doc in Claude Docs.
