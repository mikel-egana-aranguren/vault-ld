# Rendering a Vault to HTML — `vault_to_html.py`

`vault_to_html.py` renders a Vault-LD vault as a browsable static HTML site:
one page per **instance-layer** note (SPEC §4.6), with a metadata panel for
the frontmatter, the body as HTML, and the vault's wiki links turned into
real cross-page hyperlinks — the "same keystroke that asserts a triple also
... lights up ... backlinks" promise of SPEC §4.4, aimed here at a human
reader rather than a graph. It ships a baked-in JSON search index, so the
output works opened straight off disk or served from any static host
(including a GitHub Pages subpath) — no server, no network fetch, consistent
with the project's no-network-I/O posture (SECURITY.md).

**Scope: the instance layer only.** The schema layer (`Ontologies/`,
`Vocabularies/`) is not given its own pages by this tool — a vault-ld file
is as much data about its ontology as about its content, and the common case
for this renderer is a personal or team notes vault, not an ontology
browser. A link that lands on a schema note still resolves (so it is never
reported as dangling) but renders as styled, unlinked text with a tooltip
explaining where it is defined; see "How links render" below.

## Requirements

- Python 3.10+
- [`PyYAML`](https://pyyaml.org/) and
  [`markdown-it-py`](https://markdown-it-py.readthedocs.io/):

```sh
pip install pyyaml markdown-it-py
```

## Usage

```sh
python scripts/vault_to_html.py <vault> [--context PATH] [--out-dir DIR] [--title TITLE]
```

Run against the bundled example vault:

```sh
python scripts/vault_to_html.py "Vault-LD Example" --out-dir site
```

| Flag | Default | Meaning |
|---|---|---|
| `vault` (positional) | — | path to the vault root directory |
| `--context` | `<vault>/context.jsonld` | the root context document (optional — see "Rendering without a context" below) |
| `--out-dir` | `site` | where to write the HTML site |
| `--title` | the vault's directory name | the site title shown in the sidebar and page `<title>` |

The tool never deletes `--out-dir` first: re-running it overwrites the pages
for notes that still exist, but a note you've since deleted or renamed
leaves a stale file behind. Delete `--out-dir` yourself before regenerating
if that matters to you.

## How it decides what to render

Layer is determined by folder location exactly as `vault_to_rdf.py` decides
it (SPEC §3, §5.1): notes under `Ontologies/` and `Vocabularies/` are the
**schema** layer and get no page; everything else is the **instance** layer
and gets one. Dot-directories (`.git`, `.venv`, `.obsidian`, …) are never
walked — a vendored dependency's own bundled Markdown must never be
published as if it were a note.

A note with no frontmatter, or whose frontmatter fails to parse, still gets
a page: its body renders as plain Markdown with no metadata panel, same as
any "ordinary document" that doesn't participate in the graph (SPEC §4.4.1).

The vault root's **`README.md`**, if present, supplies the content of
`index.html` — the landing page — instead of also producing a separate,
near-duplicate `README.html`.

## How links render

Every frontmatter value is resolved the same way `vault_to_rdf.py` resolves
it for RDF (SPEC §4.4.1, §4.5), so a link lands on the same target in both
tools — it just renders differently depending on what that target is:

| Target | Rendered as |
|---|---|
| A wiki link (or a literal `id:` IRI) that resolves to a rendered instance note | a real hyperlink to that note's page |
| A wiki link (or IRI) that resolves to a schema note (a class, property, concept, ontology, or vocabulary) | unlinked text, dashed underline, with a tooltip naming where it's defined |
| A dangling wiki link (names no participating note) | unlinked text, styled in red, with a "dangling link" tooltip |
| An absolute `http(s)://` IRI or CURIE that matches no note in the vault | a normal external hyperlink to that IRI |
| Anything else (a plain scalar, a date, a number) | escaped text |

`tags` renders as a row of badges (and feeds the search index); `cssclasses`
is dropped, same as in RDF export — both are host-editor affordances with no
triple and no reader-facing meaning (SPEC §4.3). Every note that links to a
given page is listed under "Linked from" at the bottom of that page —
backlinks, for free, from the same wiki-link resolution.

## Rendering without a context

Unlike `vault_to_rdf.py`, a `context.jsonld` is **optional** here: wiki-link
resolution is by file name (SPEC §4.4.1) and needs no `@base` at all. Without
a context, an explicit `id:` IRI still resolves if it matches another note's
`id:`, but CURIEs (`sdo:Recipe`) have no prefix to expand and render as plain
text. A missing context is reported as a warning, not an error.

## Security notes

The vault is untrusted content (SECURITY.md), and this tool's whole job is
to turn that content into HTML a browser executes — so the guarantees below
are not incidental:

- **Markdown bodies never produce raw HTML.** `markdown-it-py` is run with
  `html=False` (its own default is `True`): a literal `<script>` or
  `<img onerror=…>` in a note's body renders as escaped text, not a tag.
- **Every frontmatter value is HTML-escaped** before it reaches the metadata
  panel, by the same rule.
- **The baked-in search index is JSON embedded in a `<script>` tag, with
  every `</` escaped to `<\/`** — a note containing a literal `</script>`
  cannot terminate that block early and inject a sibling tag.
- **Every relative link is forced to start with `./` (same-directory/child
  links) or `../`** (ones that climb up). RFC 3986 §4.2: a relative
  reference whose first path segment contains a `:` before any `/` parses as
  an absolute URI with that segment as its scheme — and vault file names are
  untrusted content that can and does contain colons (this repository's own
  test vault has a note named `ref-RePEc:zbw:hohdps:022023.md`). Without the
  prefix, a link to such a note would be silently misinterpreted by the
  browser instead of navigating to the file.
- **Reads and writes stay inside the vault / `--out-dir`.** Symlinked notes
  are skipped on read, mirroring `vault_to_rdf.py`; every write is
  re-checked against `--out-dir` before it happens.
- **No network I/O**, same as the other two tools (`disable_network()`).
- A note's body is capped at 10 MiB (bounded like `vault_to_rdf.py` bounds
  frontmatter) so one oversized file can't stall a render of the whole vault.

These guarantees are pinned as executable tests in
[`test_security.py`](test_security.py) (`TestHtmlRenderSecurity`), run by
`make test`.

> **Note** This tool only *reads* the vault; it never regenerates Markdown
> or RDF. For the RDF projection, see [`vault_to_rdf.py`](EXPORT.md); for the
> reverse direction, see [`rdf_to_vault.py`](INGEST.md).
