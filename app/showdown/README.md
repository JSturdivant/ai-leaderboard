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
          index.html         a web-app result (one self-contained file)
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
| `kind` | yes | `"text"` (writing) or `"html"` (a web app); what results are expected to be |
| `order` | no | position on the page (ascending) |
| `summary` | no | one line under the heading |

## `meta.json`

```json
{
  "model": "anthropic/claude-opus-5.5",
  "label": "Claude Opus 5.5",
  "vendor": "Anthropic",
  "generated_at": "2026-12-02T15:04:05Z",
  "provider": "OpenRouter",
  "params": {"temperature": 1.0, "reasoning": "default", "max_tokens": 64000},
  "order": 10,
  "notes": "Optional, shown under the result. E.g. 'Stripped the ```html fence from the reply.'"
}
```

`model` is required; `label` (display name) is strongly recommended. `vendor`, `generated_at` and `notes` are
shown; `provider`, `params` and anything else are kept for the record (and the future A/B mode). `order` sorts the
carousel (ascending, then by label).

## Output rules

* **Exactly one** output file per result folder.
* **Verbatim:** the model's reply as returned, no edits, no retries picked for quality. The only allowed change is
  for `html` prompts: extract the HTML from a Markdown code fence and save it as `index.html`. Say so in `notes`.
* **Text** results (`output.md` / `output.txt`) are displayed as typed: paragraphs and line breaks are kept and
  Markdown is not rendered.
* **Web apps** (`index.html`) must be one self-contained file. They run in a sandbox: no network (external scripts,
  fonts, images and `fetch` are blocked), no cookies, no top-level navigation, and `localStorage` lasts only for the
  page view. Max 5 MB. Viewers click Run to start them; they can also open them full screen or view the source.
* A model that refuses or fails still gets a result: save its reply as `output.md` and explain in `notes`.

## Checking your work

```bash
cd app
python3 -m modelfit.showdown           # lists results per prompt and every problem; exit code 1 if any
```

## Adding a prompt

Create `prompts/<new-id>/prompt.json` and `prompt.md`, and an empty `results/` folder. Prompt ids are permanent:
they are the page anchors (`/league/showdown#<prompt-id>`).
