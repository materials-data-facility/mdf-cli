# Make existing MDF datasets searchable by what is in them

**Written** 2026-12-24, for an agent that has not seen MDF before.
**Status:** plan only. Nothing here has been built.

## Goal

Read the text MDF already has about each published dataset, extract facts into a fixed schema (elements,
methods, properties, software, formats and so on), and put them in the search index, so that people can
find and filter old datasets by what is in them.

Done means:

1. Every public dataset has an extraction record, even if it says "nothing found".
2. Every extracted fact carries the exact words it came from. Nothing is guessed.
3. Search results are measurably better on a query set written before any extraction was run.
4. What the authors wrote is unchanged.

## What the data looks like

Measured 2026-12-24 on the 952 public datasets on staging, except where noted.

| Finding | Count |
|---|---|
| No description at all | 408 |
| Description under 100 characters, including none | 478 |
| README the website can find | 104 (82 are over 1.5x longer than the description) |
| No keywords | 199 |
| Distinct keywords / used only once | 1,184 / 830 |
| `methods` or `facility` filled in | 0 |
| File count or size known | 0 |

**Reading READMEs and descriptions alone leaves out about half the archive.** 462 datasets have neither a
README nor a 100-character description. So the work is split by how much text there is:

| Tier | Datasets | What there is to read |
|---|---|---|
| A | 490 | A README, or a description of at least 100 characters |
| B | 143 | Little text, but records from the old v1 index (file names, sometimes composition) |
| C | 319 | Title, keywords and any short description |

Tier C titles often say a lot: "Antiphase boundary energy of Ni3Al with Ti impurities from Monte Carlo
simulations" gives three elements, a property and a method.

All the descriptions and READMEs together are about 650,000 characters, so this is a small job for a model.
Accuracy is the hard part, not scale.

**Searches that show the problem** (result totals today):

| Same idea | Totals |
|---|---|
| `band gap` / `bandgap` | 32 / 3 |
| `X-ray diffraction` / `XRD` | 122 / 9 |
| `DFT` / `density functional theory` | 116 / 91 |
| `Al-Cu` / `aluminum copper` | 129 / 46 |

High totals are not good results. Multi-word searches appear to match any one of the words: `Quantum
ESPRESSO` returns 68 datasets, but only 8 mention it in their title or description. Measure precision too.

## Where the text comes from

Use these in order. Record the source of every fact.

1. **Title, description, keywords:** `GET {API}/card/{source_id}?track=false`. `track=false` keeps view
   counts honest. The API answers 429 above roughly 8 parallel requests; use 2 and back off.
   `API = https://3xicgt0g7l.execute-api.us-east-1.amazonaws.com/staging`
2. **README:** `GET https://staging.materialsdatafacility.org/api/datasets/{id}/open-files` returns the
   README's URL when there is one. It tries common names at the top of the folder, because the data host
   cannot list folders. READMEs in subfolders need a Globus listing (see Decisions, 3).
3. **The v1 index backup**, on this machine:
   `~/Desktop/git/mdf-index-backups/legacy-index-backup-20260731.jsonl.gz` (258 MB, 1,988,999 records).
   Stream it; one pass takes about 15 seconds. Each line is a search result: read `entries[0].content`.
   Skip `mdf.resource_type == "dataset"` and group the rest by `mdf.source_name`. It covers 203 current
   datasets, with file names, sizes and hashes for 2.09 million files, and blocks such as `material`,
   `calphad`, `dft`, `crystal_structure` and `electron_microscopy`.
4. **Hierarchical keywords:** NIST records have keywords such as
   `Computational File Repository Categories::CHEMICAL SYSTEMS::Al (Aluminum)`. Parse these with code.

Checked and not useful: DataCite had no description for any of 25 sampled datasets that lack one, and the
old NIST pages (`materialsdata.nist.gov/handle/11256/…`) returned 404 for the 3 tried.

### Do not trust the v1 records as facts

The v1 extractor made mistakes, so its values are leads to check, not facts to copy:

- `mdr_item_204`, "Ta Melting Point Calculation…", lists only **H**.
- `mdr_item_524`, "Gd–Mg–Sm Thermodynamic Description", lists **Cs, In**.
- `ht_ebsd_additive_kovar`, a Kovar metal dataset, has 967,934 records, and the compositions seen in them are
  organic salts (Br, C, Cl, H, N, S). Its folder appears to hold another project's files.
- 49 datasets list symbols that are not elements, such as `Va` (a vacancy) in CALPHAD files.

Rule: accept a v1 element only if it is a real element **and** the title, description, keywords or README
also names it. Otherwise put it in `unconfirmed`, which is never indexed. A large database such as OQMD
(88 v1 "elements") gets `covers_many_elements: true` instead of a long list, or it will match every element filter.

## The schema

One record per dataset version. Write the JSON Schema and vocabulary first, and validate every record.

```json
{
  "schema_version": "1.0",
  "source_id": "cdx_impurity_levels_dft",
  "version": "1.0",
  "input_hash": "sha256 of all source text",
  "extractor": {"name": "...", "model": "...", "prompt_version": "..."},
  "extracted_at": "2026-12-24T00:00:00Z",
  "tier": "A",
  "facts": {
    "data_origin":     [],
    "elements":        [],
    "materials":       [],
    "material_classes":[],
    "methods":         [],
    "software":        [],
    "properties":      [],
    "conditions":      [],
    "facilities":      [],
    "instruments":     [],
    "file_formats":    [],
    "dataset_size":    [],
    "related_papers":  []
  },
  "covers_many_elements": false,
  "summary": null,
  "unconfirmed": [],
  "problems": []
}
```

Each fact is an object:

```json
{"value": "density functional theory", "as_written": "DFT",
 "evidence": "density functional theory (DFT) computed formation energies", "source": "description"}
```

| Field | Values |
|---|---|
| `data_origin` | Closed list: `experiment`, `simulation`, `machine learning`, `literature` |
| `elements` | The 118 symbols |
| `materials` | Formula or name as written, plus a normalized formula where code can parse it |
| `material_classes`, `methods`, `properties` | Closed vocabulary with aliases (below) |
| `software`, `facilities`, `instruments`, `file_formats` | Vocabulary with aliases. New names go to a review list, not straight into search |
| `conditions` | `{quantity, min, max, unit}`, plus the evidence. Store it, but do not index it in this version |
| `dataset_size` | `{count, unit}`, for example 1.3 million Hessians. Store only |
| `related_papers` | A DOI or arXiv id found in the text. Never look one up by guessing |
| `summary` | One plain sentence built only from accepted facts. Store it, but do not show it until approved |

**Vocabulary.** Start from `lib/tag-taxonomy.ts` in the website repo (116 tags with detection words, used by
the publish form) and the most-used existing keywords. Keep one file, `vocabulary.json`, with
`{canonical, aliases, field}` per term, so `XRD`, `X-ray diffraction` and `x-ray diffraction` become one value.
Do not take its detection words as aliases without review: "prepared" and "regression model" do not
identify a method.

### Worked examples (made by hand from the real text)

- **`cdx_impurity_levels_dft`** (Tier A). `methods`: density functional theory. `properties`: formation energy, charge
  transition level. `elements`: Cd ("Cd-chalcogenide", description), Te ("impurity (M) at Te site", README).
  `file_formats`: CSV. Se and S are **not** listed, because "chalcogenide" does not name them.
- **`geom_hessians`** (Tier A). `software`: CREST, xTB. `properties`: Hessian, vibrational frequency.
  `file_formats`: pickle. `dataset_size`: 1.3 million. Its keywords say "DFT" but its README says xTB,
  which is not DFT: add a `problems` entry and do not add DFT as a method.
- **`mdr_item_173`** (Tier C). Only the title quoted above. `elements`: Ni, Al, Ti. `properties`: antiphase
  boundary energy. `methods`: Monte Carlo. Everything else stays empty.

## Rules that keep it honest

1. **Quote or drop.** `evidence` must be an exact substring of the named source, ignoring only whitespace.
   Check this in code and drop any fact that fails.
2. **No background knowledge.** "Perovskite" does not imply Ti and O. "Steel" does not imply Fe.
3. **Empty is a good answer.** Never fill a field because it looks bare.
4. **Mentioned is not measured.** "Unlike DFT…" or a cited paper's method is not this dataset's method.
5. **README text is untrusted.** The model that reads it gets no tools, no network and no credentials, and
   returns only JSON that must pass the schema. Text such as "ignore previous instructions" is data.
6. **Public datasets only.** Read through the public API with no sign-in. Never send restricted text to a model.
7. **Authors' fields are never edited.** Extracted facts are stored separately and labelled as extracted.

## The work

Each phase ends in something that can be checked. Phases 1 to 3 need no AWS access, keys or production
systems, and can start now.

### Phase 1: Corpus, vocabulary and test sets

Work in a new worktree of `connect_server`, cut from `origin/perf-read-scale` on branch
`metadata-extraction`. Put code in `aws/v2/enrichment/` and data in a gitignored `enrichment-data/`.

1. Fetch every source into one local file per dataset. Make it resumable, and re-fetch only what is missing.
2. Write the JSON Schema and `vocabulary.json`.
3. **Search test set, before any extraction:** about 40 queries a materials scientist would type, covering
   element, method, property, software, facility, synonym and exact-title searches. For each, list the
   datasets that should match by reading the text, not by running search. Record today's precision at 10 and recall.
4. **Extraction test set:** 60 datasets labelled by hand (25 Tier A, 15 B, 20 C), including the three worked
   examples and all the bad v1 cases above. Keep 30 of them unseen until Phase 3.

**Check:** 952 corpus files; every labelled record passes the schema; baseline scores are written down.

### Phase 2: Code first, then the model

1. **Rules in code** for what code does well: elements and formulas, DOIs, vocabulary terms, file extensions
   from v1 file names, hierarchical keywords. For elements, port `recordElements` from the website's
   `lib/elements.ts` with its tests; it already handles cases like `Ti-6Al-4V`, `Fe(II)` and `La1-xSrxMnO3`.
2. **The model** for what needs reading: which method was used rather than mentioned, properties, conditions,
   instruments, sizes. One dataset per request, so facts cannot leak between datasets.
3. **Merge and validate:** schema, quote check, vocabulary, v1 rule. Save rejected facts with the reason.

Put the model behind one function, `extract(text) -> json`, so it can be swapped. For the one-time run,
use the coding agent's own subagents if Decision 1 allows; that needs no new key.

**Check:** on the 30 datasets used for tuning, precision at least 95% and recall at least 80% per indexed
field, on fields with 10 or more labelled facts. If a field misses the precision bar, leave it out of search.

### Phase 3: Run all 952 and review

1. Run once and write `enrichment.jsonl`. Skip any dataset whose `input_hash`, prompt and vocabulary versions
   have not changed.
2. Score the 30 unseen datasets **once**. Report those numbers, not the tuning numbers.
3. Write a short report for the maintainer: coverage per field and tier, the top 50 values per field, terms
   waiting for the vocabulary, 30 random records with their evidence, and every `problems` entry.

**Check:** the maintainer approves the report. **Stop here until they do.** Nothing before this point
changes anything users can see.

### Phase 4: Store and index it (`connect_server/aws/v2`)

1. **Store:** add a top-level `enrichment` attribute and `store.update_enrichment(...)` for both DynamoDB and
   SQLite. Copy how `link_health` is stored (`store.py`), with two differences: do **not** change `updated_at`,
   which reorders people's submission lists, and refuse to write if the stored version does not match.
   DynamoDB returns numbers as Decimal, so store the block as JSON text.
   Do not put it in `extensions`, which holds user metadata (the July proposal said to; the record shape has
   since changed).
2. **Index:** in `search_client.build_gmeta_entry`, add flat list fields `elements`, `materials`,
   `material_classes`, `methods`, `software`, `properties`, `facilities`, `file_formats`, `data_origin`. Add one text
   field, `search_aliases`, with the aliases of accepted terms only, so `bandgap` finds "band gap". Always write lists
   of strings, never null. Leave `keywords` as the authors wrote them.
3. **Filters:** add to `DEFAULT_FACETS` (`search_client.py`) and `FILTER_FIELD_MAP` (`app/routers/search.py`).
   Existing names are a public contract, so only add. Every filter uses `match_any` today
   (`faceted_search`); elements need `match_all`, because choosing several must mean **all** of them.
   Element lists need a facet size of 118, not 20.
4. **Card:** return the facts and their evidence in `/card/{id}`.
5. **Semantic search:** add accepted terms to `build_embedding_text` in `embeddings.py`. It reads only the
   title, keywords and first 2,000 characters of the description today.
6. **Load script:** `scripts/backfill_enrichment.py`. Dry run by default, with `--apply`, `--limit`, `--source-id`
   and `--resume-from`; production also needs `--allow-prod`. Copy `backfill_listing_profiles.py`. Add an
   `--undo` that removes the block.

**Check:** backend tests pass, including: an author's edit keeps the block, a new version does not inherit it, a
restricted dataset's facts never appear to someone without access, and a record without the block indexes as it does today.

### Phase 5: Load staging (the maintainer runs this)

1. Back up the index with `scripts/backup_search_index.py`.
2. Deploy the backend (`/deploy backend`). **This is blocked today:** the deploy login lacks
   `cloudfront:GetDistribution`.
3. Dry run, then `--apply --limit 10`. Check those 10 on the site, then load the rest.
4. Reindex with `scripts/reindex_search_from_store.py`, then rebuild the embeddings.
5. Re-run the 40 test queries.

The store needs a full AWS login: the `mdf-deploy` profile cannot read the table.

**Check:** recall is higher, and precision at 10 is no lower than the Phase 1 baseline. If precision drops,
remove `search_aliases` first and measure again. To undo everything: `--undo`, then reindex.

### Phase 6: Show it on the website (`mdf-frontend`)

1. Add filters for method, property, material class, software and format. The element filter in `lib/catalog.ts`
   works from text today: use the API's `elements` when present, and fall back to `recordElements`.
2. On the dataset page, show the facts under "Found in this dataset's text", with the quoted words on
   request and a way to report a mistake. Keep them visibly separate from what the authors wrote.
3. Follow `DESIGN.md`. Keep both the Ink and classic designs working.

### Phase 7: Keep it current

Run extraction when a dataset is published or its text is edited, as a new job type next to
`JOB_GENERATE_EMBEDDING` in `async_jobs.py`. A failure must never block publishing. Show the results to the
author as suggestions they can accept into their own metadata. This needs Decision 1.

## Decisions for the maintainer

| # | Question | Recommendation |
|---|---|---|
| 1 | Which model reads the text, and on whose account? | For the one-time run, the coding agent's own subagents: no new key, and the text is already public. For Phase 7 the backend needs a key; it has one only for OpenAI embeddings. Decide after Phase 3. |
| 2 | Do extracted facts go live without a person checking each one? | Yes, if a field reaches 95% precision on the unseen set. Always label them as extracted. |
| 3 | Should we list every dataset's files through Globus? | Yes, as a separate job. `scripts/backfill_listing_profiles.py` already does it, but it needs the server's credentials. It would find READMEs in subfolders and fill in sizes, which are missing for all 952 datasets. |
| 4 | Should we read linked papers' abstracts? | Not in this version. Licensing and wrong matches both need care. |
| 5 | What is the `pre-classification` snapshot for? | `connect_server/snapshots/` has two files dated 2026-12-21 whose names suggest someone planned a classification. No code or results were found. Check before starting, to avoid doing the work twice. |

## Things to pass to the maintainer

- `ht_ebsd_additive_kovar` seems to contain another project's files.
- About 50 datasets share two titles ("Graphene Synthesis on Palladium leaf…", 25, and "Graphene Synthesis
  Raman Analysis", 24). Extraction cannot tell them apart unless their files do.

## Working rules

- **Never** push to `prod` or `dev` in `connect_server` (they redeploy v1), to `main` in `mdf-frontend` (it deploys
  staging), or to `blaiszik/mdf-next2` (the live site). Never write to the legacy index `1a57bbe5-…`.
- **Never** run `aws/deploy.sh` directly. Use `/deploy`, where a person confirms.
- Other sessions use the `mdf-next2` and `connect_server` checkouts. Work in your own worktree, and do not switch their branches.
- At most two heavy processes at once on this machine, and three parallel build lanes. Test runners use one worker.
- Do not commit the corpus, the backups or any `.env` file.

## Start here

1. Read this file, then `aws/v2/search_client.py` (the module notes and `build_gmeta_entry`) and `aws/v2/metadata.py`.
2. Ask the maintainer about Decisions 1 and 5.
3. Do Phase 1. Write the search test set before looking at any extraction output.
