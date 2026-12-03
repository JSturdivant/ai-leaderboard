# Showdown artifacts

This folder holds the prompts and model results shown at `/league/showdown` (League of Models → Showdown).
The site reads it on every request, so new results appear as soon as the files land; no build or restart needed.
Deployments can point elsewhere with `MODELFIT_SHOWDOWN_DIR`.

## Layout

```
showdown/
  prompts/
    <prompt-id>/
      prompt.json            what the prompt is (below)
      prompt.md              the exact prompt text sent to every model, verbatim
      results/
        <result-id>/
          meta.json          which model produced it, and how (below)
          output.md          a text result, or
          output.txt         a text result, or
          index.html         a web-app result (one self-contained file), or
          output.png         an image result (also output.jpg / output.jpeg / output.webp)
```

**Ids** (folder names) are lowercase: `^[a-z0-9][a-z0-9._-]{0,95}$`. Anything else is ignored.

**Result ids:** use the model's OpenRouter-style id with `/` replaced by `--`, e.g. `anthropic--claude-opus-5.5`,
`openai--gpt-5.5`, `google--gemini-3-pro`. For a second run of the same model, add a suffix: `openai--gpt-5.5-high`.

## `prompt.json`

```json
{"title": "Haiku: young love and aging", "kind": "text", "order": 1, "summary": "One line on what this tests."}
```

| field | required | meaning |
|---|---|---|
| `title` | yes | shown as the prompt's heading |
| `kind` | yes | `"text"` (writing), `"html"` (a web app) or `"image"` (image generation); what results are expected to be |
| `models` | no | run this prompt on **only** these models (OpenRouter ids), instead of the standard set. The League of Models logo prompt uses this for image-generation models. `python3 -m modelfit.showdown` flags a result from any other model |
| `order` | no | position on the page (ascending) |
| `summary` | no | one line under the heading |
| `max_cost_usd` | no | the most one model may spend on one result for this prompt (the game prompt uses **5**). Shown on the page as "Cost cap"; see **Cost cap** below |
| `reference` | no | answer key shown collapsed under the prompt as "Reference answer" (for prompts with a known answer, e.g. math). Keep it **out of `prompt.md`**: that file is exactly what the models receive |

## `meta.json`

```json
{
  "model": "anthropic/claude-opus-5.5",
  "label": "Claude Opus 5.5",
  "vendor": "Anthropic",
  "generated_at": "2026-12-02T15:04:05Z",
  "released_at": "2026-09-22",
  "provider": "OpenRouter",
  "params": {"temperature": 1.0, "reasoning": "default", "max_tokens": 64000},
  "usage": {"input_tokens": 412, "output_tokens": 9873, "reasoning_tokens": 2210},
  "latency": {"ttft_s": 1.84, "total_s": 96.2},
  "cost_usd": 0.2468,
  "order": 10,
  "notes": "Optional, shown under the result. E.g. 'Stripped the ```html fence from the reply.'"
}
```

### Run stats (shown at the bottom of each result)

Record these for every run; any that are missing are simply not shown.

| field | meaning |
|---|---|
| `usage.input_tokens` | prompt tokens billed |
| `usage.output_tokens` | completion tokens billed, **including** reasoning tokens |
| `usage.reasoning_tokens` | of those, hidden reasoning/thinking tokens (0 or omit if none) |
| `latency.ttft_s` | seconds from sending the request to the first streamed token (needs streaming) |
| `latency.total_s` | seconds from sending the request to the last token |
| `latency.tokens_per_s` | optional; if omitted the site computes `output_tokens / (total_s - ttft_s)` |
| `cost_usd` | what the request actually cost in USD (e.g. OpenRouter's `usage.cost`), not an estimate from list price |

The model picker above each prompt's results also compares runs at a glance: a **Cost** row (a stack of 1 to 5 dollar bills, on a log
scale from the cheapest to the dearest run on that prompt) and a **Total time** row (a stopwatch whose ring fills to that
run's `latency.total_s` as a share of the slowest run on that prompt). Both come from `cost_usd` and `latency.total_s`.

All values are non-negative numbers. Take tokens and cost from the provider's response, not a local tokenizer.
Measure latency on the client around a single streamed request (no retries; a retried run is a new run).

`model` is required; `label` (display name) is strongly recommended. `vendor`, `generated_at` and `notes` are
shown; `provider`, `params` and anything else are kept for the record (and the future A/B mode). `order` sorts the
carousel (ascending). Within one `order`, results are listed **newest model release first**, then by label:
`released_at` (`YYYY-MM-DD`, the model's release date from the OpenRouter catalog) drives that default order, and a
result without it sorts last. Record `released_at` on every new result — the page's default comparison order depends
on it.

## Output rules

* **Exactly one** output file per result folder.
* **Verbatim:** the model's reply as returned, no edits, no retries picked for quality. The only allowed change is
  for `html` prompts: extract the HTML from a Markdown code fence and save it as `index.html`. Say so in `notes`.
* **Text** results (`output.md` / `output.txt`) are displayed as typed: paragraphs and line breaks are kept and
  Markdown is not rendered.
* **Images:** for an image-generation model, save the image it returns, unedited, as `output.png` (or `.jpg` /
  `.jpeg` / `.webp`, matching what was returned; max 10 MB). If it replies with text instead, save that as `output.md`.
  If it returns several images, keep the first and say so in `notes`.
* **League of Models logo** (`ascii-league-of-models-logo`): one result, picked at random on each page load, is shown
  as the logo at the top of the Showdown page with only a "Logo by <label>" caption; the prompt is not listed below it.
* **Web apps** (`index.html`) must be one self-contained file. They run in a sandbox: no network (external scripts,
  fonts, images and `fetch` are blocked), no cookies, no top-level navigation, and `localStorage` lasts only for the
  page view. Max 5 MB. The site stops arrow keys, Space, PageUp/PageDown, Home and End from scrolling the page while the
  game has focus (the game still receives them), so apps need no `preventDefault` of their own for those. Viewers click Run to start them; they can also open them full screen or view the source.
* **Text formatting:** text results, prompts and reference answers are shown as formatted text, not raw: paragraphs
  (a single newline is a line break, so poems keep their lines), `#` headings, `**bold**`, `*italic*`, `` `code` ``,
  fenced code blocks, lists and `>` quotes. Links, images, tables and raw HTML are not interpreted. Save the reply
  unchanged.
* **No touch input:** games are keyboard (and mouse) only. The site blocks touch events and touch-type pointer events
  inside every app and disables touch panning/zooming, so on-screen touch controls would not work. Do not ask for them.
* **Math:** on the site, `$...$` and `\(...\)` (inline) and `$$...$$` and `\[...\]` (display) are typeset as LaTeX in
  prompts, reference answers and text results. Save the model's reply unchanged; anything that is not valid LaTeX, and
  `$` used as currency (`$5 and $6`), is left as typed. Math in web-app results is up to the app.
* A model that refuses or fails still gets a result: save its reply as `output.md` and explain in `notes`.

## Cost cap

A prompt with `max_cost_usd` (the game prompt: **$5.00 per model**) must never cost more than that for a result.

* Before each run set the output limit (`max_tokens` / reasoning budget) so that input price x input tokens + output
  price x `max_tokens` is at most the cap. Use the provider's current price for that model.
* After the run, record the provider-reported `cost_usd`. It must be at most the cap and is required whenever the prompt
  has a cap.
* A run that hits the limit and is cut off is still a result: save what was returned, and say so in `notes`. Never raise
  the limit, retry, or add a second paid attempt to get a better answer.
* `python3 -m modelfit.showdown` fails when a result has no `cost_usd` or is over the cap.

## Checking your work

```bash
cd app
python3 -m modelfit.showdown           # lists results per prompt and every problem; exit code 1 if any
```

## Adding a prompt

Create `prompts/<new-id>/prompt.json` and `prompt.md`, and an empty `results/` folder. Prompt ids are permanent:
they are the page anchors (`/league/showdown#<prompt-id>`).
