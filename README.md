# Aventon Scraper

End-to-end scraper for [aventon.com](https://www.aventon.com/) — primary target is the `/collections/ebikes` storefront. Walks the site through categories → product links → full product details, then exports both a raw JSON dataset and a Shopify-ready variant-wise CSV.

A built-in scheduler can run the pipeline on a weekly cadence.

## Output

| File | Contents |
|---|---|
| `aveton_product_details.json` | Full scraped dataset — one entry per product with title, vendor, description, options, images, specs, and per-variant price/SKU/inventory. |
| `aveton_products_shopify_<timestamp>.csv` | Shopify product CSV — one row per variant, ready for [Shopify Bulk Import](https://help.shopify.com/en/manual/products/import-export). Generated automatically on each run. |
| `aveton_products_shopify_sample.csv` | Sample Shopify CSV from a past run, included as a reference. |

## Install

```bash
python -m venv venv
venv\Scripts\activate         # Windows
# source venv/bin/activate    # macOS / Linux
pip install -r requirements.txt
```

## Run

```bash
python aventon_scraper.py
```

This starts the **scheduler loop**:

- On first run (no `scheduler.json`), runs the pipeline immediately.
- On subsequent invocations, reads `next_run` and either runs now (if due) or sleeps and re-checks.
- Default cadence: **every week**.

Stop with `Ctrl+C`.

### One-off run

Edit the `__main__` block at the bottom of `aventon_scraper.py` to call `run_scraper()` directly instead of the scheduler loop.

### Tunables (top of `aventon_scraper.py`)

| Constant | Purpose | Default |
|---|---|---|
| `BASE_URL` | Site root | `https://www.aventon.com` |
| `TARGET_URL` | Listing page used as the entry point | `{BASE_URL}/collections/ebikes` |
| `MAX_RETRIES` | Attempts per HTTP request | `3` |
| `RETRY_BACKOFF` | Base for exponential backoff between retries | `2` |
| `REQUEST_TIMEOUT` | Per-request timeout (seconds) | `30` |

## Pipeline

1. **Categories** — fetches the listing page and walks the in-page collection links. Saved to `categories.json`.
2. **Product links** — for each category page, collects product URLs from the product grid. Saved to `aveton_products_links.json`.
3. **Product details** — for each product page, parses the Shopify product object + page HTML to extract:
   - Title, vendor, description
   - Options + per-variant price, SKU, availability
   - Gallery images
   - Specs (where present)
   Saved to `aveton_product_details.json`.
4. **Shopify export** — flattens to variant-wise rows and writes a timestamped CSV.

## Notes

- The source script writes intermediate filenames with a typo: `aveton_*` instead of `aventon_*`. This is preserved across the codebase and `.gitignore` so re-runs don't accidentally commit those.
- Aventon is a Shopify storefront — most product structure is already in the page's Shopify product object. The scraper parses HTML primarily for category discovery and pagination.
- Intermediates (`categories.json`, `aveton_products_links.json`) and scheduler state are git-ignored — they regenerate on every run.
