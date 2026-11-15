#!/usr/bin/env python3
"""
vault_to_html.py — Render a Vault-LD vault as a browsable static HTML site.

Walks a vault exactly as vault_to_rdf.py does (same discovery, frontmatter
parsing, and wiki-link grammar), but instead of emitting triples it renders
one HTML page per **instance-layer** note (SPEC §4.6): a metadata panel for
the frontmatter, the body as HTML, and the vault's wiki links turned into
real cross-page hyperlinks — the "same keystroke that asserts a triple also
... lights up ... backlinks" promise of SPEC §4.4, aimed at a human reader
rather than a graph. The schema layer (Ontologies/, Vocabularies/) is not
given its own pages in this tool: a link landing on a schema note still
resolves (so it is never reported as dangling) but renders as styled,
unlinked text, since there is no page to send the reader to.

The output is a self-contained static site: relative links throughout, a
baked-in JSON search index (no server, no network fetch — consistent with
the project's no-network-I/O posture, SECURITY.md), so `out-dir/index.html`
works equally well opened directly from disk or served from any host,
including a GitHub Pages subpath.

Usage:
    python scripts/vault_to_html.py "Vault-LD Example" --out-dir site
    python scripts/vault_to_html.py VAULT --context VAULT/context.jsonld --out-dir site --title "My Notes"
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from string import Template

from markdown_it import MarkdownIt

from vault_to_rdf import (
    HOST_KEYS,
    Context,
    canonical_keywords,
    context_base,
    disable_network,
    governing,
    iri_safe,
    is_wikilink,
    load_context,
    locate,
    parse_frontmatter,
    type_values,
    wikilink_name,
    wikilink_target,
    within_root,
)

# Markdown bodies are untrusted vault content (SECURITY.md): `html=False` is
# the whole of the XSS defence for this tool — it makes markdown-it-py
# escape any literal `<tag>` in a note instead of passing it through, so a
# hostile note cannot inject a <script> into the generated site. (The
# library defaults to `html=True`; this must stay an explicit override.)
_MD = MarkdownIt("commonmark", {"html": False})

# A note's body is not bounded by vault_to_rdf's frontmatter cap (that binds
# the YAML block only), so a hostile vault could otherwise stall the render
# with one huge file. Generous enough for any legitimate note.
MAX_BODY_BYTES = 10 << 20  # 10 MiB


def read_note_body(path: Path) -> str | None:
    """Return a note's Markdown body (frontmatter stripped, if present),
    bounded in size like parse_frontmatter (SECURITY.md)."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            text = fh.read(MAX_BODY_BYTES + 1)
    except (OSError, UnicodeDecodeError) as e:
        print(f"warning: {path.name}: unreadable ({e.__class__.__name__}) "
              f"— note skipped", file=sys.stderr)
        return None
    if len(text.encode("utf-8", "ignore")) > MAX_BODY_BYTES:
        print(f"warning: {path.name}: note exceeds {MAX_BODY_BYTES} bytes "
              f"— rendered truncated", file=sys.stderr)
        text = text[:MAX_BODY_BYTES]
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            return parts[2]
    return text


_H1 = re.compile(r"^#\s+(.+?)\s*$")


def extract_title(body: str, fallback: str) -> tuple[str, str]:
    """Pull a leading ATX H1 out as the page title (shown once, in the page
    chrome, rather than duplicated in the rendered body) — the convention
    every example note in this repo already follows."""
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "":
            continue
        m = _H1.match(line)
        if m:
            return m.group(1).strip(), "\n".join(lines[:i] + lines[i + 1:])
        break
    return fallback, body


_TAG = re.compile(r"<[^>]+>")


def plain_excerpt(body_html: str, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", _TAG.sub(" ", body_html)).strip()
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def esc(value) -> str:
    import html as _html
    return _html.escape(str(value), quote=True)


def wikilink_alias(token: str) -> str | None:
    """The display half of `[[name|alias]]`, or None (SPEC §4.4.1: the
    alias is display-only and plays no part in resolution)."""
    inner = token.strip()[2:-2]
    if "|" in inner:
        return inner.split("|", 1)[1].strip()
    return None


def canon_rel(rel: Path) -> Path:
    """The vault root's README.md becomes index.html, not a separate,
    near-duplicate README.html; every link to it is rewritten to match."""
    return Path("index") if rel == Path("README") else rel


def relative_url(from_rel: Path, to_rel: Path) -> str:
    """A same-site relative href from one page to another, both given as
    vault-relative paths without a suffix.

    RFC 3986 §4.2: a relative reference whose first path segment contains a
    ':' before any '/' is indistinguishable from an absolute URI with a
    scheme (`ref-RePEc:zbw:...` would be read as scheme "ref-RePEc"). Vault
    file names are untrusted and this repo's own example data hits this
    case, so every same/sub-directory link is forced to start with './'.
    """
    to_html = canon_rel(to_rel).with_suffix(".html").as_posix()
    from_dir = from_rel.parent.as_posix()
    rel = posixpath.relpath(to_html, start=from_dir if from_dir != "." else ".")
    if not rel.startswith("../"):
        rel = "./" + rel
    return rel


def root_prefix(current_rel: Path) -> str:
    """The '../'-chain from a page back to the site root, for the search
    index's root-relative URLs."""
    depth = len(current_rel.parent.parts)
    return "../" * depth


@dataclass
class ResolvedLink:
    kind: str  # "page" | "schema" | "dangling" | "external" | "literal"
    display: str
    target_rel: Path | None = None   # vault-relative, no suffix — kind "page"
    href: str | None = None          # absolute URL — kind "external"
    title: str | None = None         # tooltip — kind "schema"/"dangling"


@dataclass
class NoteIndex:
    vault: Path
    ctx: Context
    warnings: list
    by_name: dict = field(default_factory=dict)      # stem -> (Path, layer)
    by_relpath: dict = field(default_factory=dict)   # vault-rel, no suffix -> (Path, layer)
    by_iri: dict = field(default_factory=dict)       # absolute IRI -> (Path, layer)
    iri_of: dict = field(default_factory=dict)       # Path -> its own minted/explicit IRI
    _onto_base_cache: dict = field(default_factory=dict)

    def _schema_base(self, gov_path: Path) -> str:
        onto_dir = gov_path.parent
        if onto_dir not in self._onto_base_cache:
            self._onto_base_cache[onto_dir] = context_base(
                onto_dir / "context.jsonld", self.warnings) or ""
        return self._onto_base_cache[onto_dir]

    def _data_base(self, path: Path) -> str:
        d = path.parent
        while d != self.vault and not (d / "context.jsonld").exists():
            d = d.parent
        if d == self.vault:
            return self.ctx.base
        return context_base(d / "context.jsonld", self.warnings) or self.ctx.base

    def register(self, path: Path, fm: dict | None, layer: str) -> None:
        """Mint this note's identity and index it by name, vault-relative
        path, and absolute IRI (SPEC §4.4.1, §4.5) — mirroring
        vault_to_rdf.py's resolve_iri/subject_iri so a link resolves to the
        same target in both tools, even though schema notes get no page here."""
        explicit_id = fm.get("@id") if fm else None
        if isinstance(explicit_id, str) and explicit_id.strip().startswith(("http://", "https://")):
            iri = explicit_id.strip()
        else:
            if layer == "schema":
                gov_path, _name = governing(path, self.vault)
                base = self._schema_base(gov_path) if gov_path else ""
            else:
                base = self._data_base(path)
            iri = base + iri_safe(path.stem)

        rel = path.relative_to(self.vault).with_suffix("").as_posix()
        if path.stem in self.by_name and self.by_name[path.stem][0] != path:
            self.warnings.append(
                f"ambiguous note name '{path.stem}' ({self.by_name[path.stem][0].relative_to(self.vault)}, "
                f"{path.relative_to(self.vault)}): bare wiki links to it resolve "
                f"unpredictably — use a path-qualified link or an explicit @id")
        else:
            self.by_name[path.stem] = (path, layer)
        self.by_relpath[rel] = (path, layer)
        self.by_iri.setdefault(iri, (path, layer))
        self.iri_of[path] = iri

    def _target_for(self, path: Path, layer: str, display: str) -> ResolvedLink:
        if layer == "data":
            rel = Path(path.relative_to(self.vault).with_suffix("").as_posix())
            return ResolvedLink(kind="page", display=display, target_rel=rel)
        _gov_path, name = governing(path, self.vault)
        return ResolvedLink(kind="schema", display=display,
                             title=f'defined in "{name}" — part of the schema layer, not rendered')

    def resolve(self, token) -> ResolvedLink:
        if is_wikilink(token):
            raw_target = wikilink_target(token)
            name = wikilink_name(token)
            display = wikilink_alias(token) or name
            entry = None
            if "/" in raw_target:
                hits = {relp: v for relp, v in self.by_relpath.items()
                        if relp == raw_target or relp.endswith("/" + raw_target)}
                if len(hits) == 1:
                    entry = next(iter(hits.values()))
                elif len(hits) > 1:
                    self.warnings.append(
                        f"wiki link [[{raw_target}]] is ambiguous even with its path "
                        f"— {len(hits)} notes match")
                    entry = hits[sorted(hits)[0]]
            if entry is None:
                entry = self.by_name.get(name)
            if entry is None:
                self.warnings.append(f"dangling wiki link [[{name}]]")
                return ResolvedLink(kind="dangling", display=display,
                                    title=f'dangling link — no note named "{name}" in the vault')
            path2, layer2 = entry
            return self._target_for(path2, layer2, display)

        if not isinstance(token, str):
            return ResolvedLink(kind="literal", display=str(token))
        s = token.strip()
        if s.startswith(("http://", "https://")):
            entry = self.by_iri.get(s)
            if entry:
                path2, layer2 = entry
                return self._target_for(path2, layer2, path2.stem)
            return ResolvedLink(kind="external", display=s, href=s)
        if ":" in s:
            prefix, _, _local = s.partition(":")
            if prefix in self.ctx.prefixes:
                iri = self.ctx.expand_curie(s)
                entry = self.by_iri.get(iri)
                if entry:
                    path2, layer2 = entry
                    return self._target_for(path2, layer2, path2.stem)
                return ResolvedLink(kind="external", display=s, href=iri)
        return ResolvedLink(kind="literal", display=s)


def link_html(rl: ResolvedLink, from_rel: Path) -> str:
    if rl.kind == "page":
        return f'<a href="{esc(relative_url(from_rel, rl.target_rel))}">{esc(rl.display)}</a>'
    if rl.kind == "external":
        return (f'<a href="{esc(rl.href)}" rel="noopener noreferrer" '
                f'target="_blank">{esc(rl.display)}</a>')
    if rl.kind in ("schema", "dangling"):
        cls = "vl-schema" if rl.kind == "schema" else "vl-dangling"
        title = f' title="{esc(rl.title)}"' if rl.title else ""
        return f'<span class="{cls}"{title}>{esc(rl.display)}</span>'
    return esc(rl.display)


def render_values(raw, index: "NoteIndex", from_rel: Path) -> str:
    values = raw if isinstance(raw, list) else [raw]
    return ", ".join(link_html(index.resolve(v), from_rel) for v in values)


# ---------------------------------------------------------------------------
# Static assets — plain vanilla JS/CSS, no CDN, no build step: a search that
# needs a network fetch would contradict the project's no-network-I/O
# posture, and the index is embedded per-page precisely so the site works
# opened straight off disk (file://), where `fetch()` of a sibling file is
# blocked by browsers.
# ---------------------------------------------------------------------------

STATIC_CSS = """
:root { color-scheme: light dark; --fg:#1b1f23; --bg:#fff; --muted:#6a737d;
  --border:#e1e4e8; --accent:#6f42c1; --panel:#f6f8fa; }
@media (prefers-color-scheme: dark) {
  :root { --fg:#e6edf3; --bg:#0d1117; --muted:#8b949e; --border:#30363d;
    --accent:#b48bff; --panel:#161b22; }
}
* { box-sizing: border-box; }
body { margin:0; color:var(--fg); background:var(--bg); display:flex; min-height:100vh;
  font: 16px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }
a { color: var(--accent); }
nav.vl-sidebar { width: 280px; flex: none; padding: 1rem; border-right: 1px solid var(--border);
  overflow-y: auto; height: 100vh; position: sticky; top: 0; }
nav.vl-sidebar .vl-site-title { font-weight: 600; display:block; margin-bottom: .75rem; }
nav.vl-sidebar ul { list-style: none; margin: 0; padding-left: 1rem; }
nav.vl-sidebar > ul { padding-left: 0; }
nav.vl-sidebar li { margin: .15rem 0; }
nav.vl-sidebar .vl-folder { color: var(--muted); font-size: .85rem; text-transform: uppercase;
  letter-spacing: .03em; }
nav.vl-sidebar a.vl-active { font-weight: 600; }
main { flex: 1; min-width: 0; padding: 2rem clamp(1rem, 4vw, 4rem); max-width: 860px; }
#vl-search { width: 100%; padding: .4rem .6rem; margin-bottom: .75rem; border: 1px solid var(--border);
  border-radius: 6px; background: var(--bg); color: var(--fg); }
#vl-search-results { margin-bottom: 1rem; }
#vl-search-results div { padding: .3rem 0; border-bottom: 1px dashed var(--border); }
#vl-search-results .vl-hit-path { color: var(--muted); font-size: .8rem; display:block; }
table.vl-meta { border-collapse: collapse; width: 100%; margin: 1rem 0 2rem; font-size: .92rem; }
table.vl-meta th, table.vl-meta td { text-align: left; padding: .35rem .6rem; border-bottom: 1px solid var(--border); vertical-align: top; }
table.vl-meta th { color: var(--muted); font-weight: 500; width: 10rem; }
code.vl-iri { background: var(--panel); padding: .1rem .3rem; border-radius: 4px; word-break: break-all; }
.vl-tags span { display: inline-block; background: var(--panel); border: 1px solid var(--border);
  border-radius: 999px; padding: .05rem .6rem; margin: 0 .3rem .3rem 0; font-size: .82rem; }
.vl-schema, .vl-dangling { border-bottom: 1px dashed var(--muted); cursor: help; }
.vl-dangling { color: #cf222e; }
.vl-backlinks { margin-top: 3rem; padding-top: 1rem; border-top: 1px solid var(--border); }
.vl-backlinks h2 { font-size: 1rem; color: var(--muted); }
pre { background: var(--panel); padding: .75rem 1rem; overflow-x: auto; border-radius: 6px; }
code { background: var(--panel); padding: .1rem .3rem; border-radius: 4px; }
pre code { background: none; padding: 0; }
"""

STATIC_JS = """
(function () {
  var box = document.getElementById("vl-search");
  var out = document.getElementById("vl-search-results");
  if (!box || !out) return;
  var dataEl = document.getElementById("vl-search-index");
  var entries = JSON.parse(dataEl.textContent);
  var ROOT = box.getAttribute("data-root-prefix") || "";

  function toHref(url) {
    var full = ROOT + url;
    var firstSeg = full.split("/")[0];
    if (!full.startsWith("../") && !full.startsWith("./") && firstSeg.indexOf(":") !== -1) {
      full = "./" + full;
    }
    return full;
  }

  function score(entry, tokens) {
    var s = 0;
    var title = entry.title.toLowerCase();
    var body = (entry.excerpt + " " + entry.tags.join(" ")).toLowerCase();
    for (var i = 0; i < tokens.length; i++) {
      var t = tokens[i];
      if (title.indexOf(t) !== -1) s += 5;
      if (body.indexOf(t) !== -1) s += 1;
      if (s === 0) return -1;
    }
    return s;
  }

  box.addEventListener("input", function () {
    var q = box.value.trim().toLowerCase();
    out.innerHTML = "";
    if (!q) return;
    var tokens = q.split(/\\s+/);
    var hits = [];
    for (var i = 0; i < entries.length; i++) {
      var sc = score(entries[i], tokens);
      if (sc > 0) hits.push([sc, entries[i]]);
    }
    hits.sort(function (a, b) { return b[0] - a[0]; });
    hits.slice(0, 20).forEach(function (pair) {
      var e = pair[1];
      var div = document.createElement("div");
      var a = document.createElement("a");
      a.href = toHref(e.url);
      a.textContent = e.title;
      var pathSpan = document.createElement("span");
      pathSpan.className = "vl-hit-path";
      pathSpan.textContent = e.url;
      div.appendChild(a);
      div.appendChild(pathSpan);
      out.appendChild(div);
    });
  });
})();
"""

PAGE_TEMPLATE = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$page_title · $site_title</title>
<link rel="stylesheet" href="${root}_static/style.css">
</head>
<body>
<nav class="vl-sidebar">
  <a class="vl-site-title" href="${root}index.html">$site_title_esc</a>
  <input id="vl-search" type="search" placeholder="Search notes…" data-root-prefix="$root" autocomplete="off">
  <div id="vl-search-results"></div>
  $nav_html
</nav>
<main>
<h1>$page_title</h1>
$meta_html
$body_html
$backlinks_html
</main>
<script type="application/json" id="vl-search-index">$search_index_json</script>
<script src="${root}_static/search.js"></script>
</body>
</html>
""")


def build_nav_html(tree: dict, current_rel: Path) -> str:
    """Render the sidebar nav tree. `tree` maps folder-name -> (subtree dict,
    list of (title, vault-rel Path) leaf entries) recursively; see build_tree()."""

    def walk(node: dict) -> str:
        parts = []
        for name in sorted(node["dirs"]):
            parts.append(f'<li><span class="vl-folder">{esc(name)}</span>'
                        f'<ul>{walk(node["dirs"][name])}</ul></li>')
        for title, rel in sorted(node["pages"], key=lambda t: t[0].lower()):
            href = relative_url(current_rel, rel)
            active = " vl-active" if rel == current_rel else ""
            parts.append(f'<li><a class="{active.strip()}" href="{esc(href)}">{esc(title)}</a></li>')
        return "".join(parts)

    return f"<ul>{walk(tree)}</ul>"


def build_tree(pages: list[tuple[str, Path]]) -> dict:
    root = {"dirs": {}, "pages": []}
    for title, rel in pages:
        node = root
        for part in rel.parts[:-1]:
            node = node["dirs"].setdefault(part, {"dirs": {}, "pages": []})
        node["pages"].append((title, rel))
    return root


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Render a Vault-LD vault as a browsable static HTML site with search.")
    ap.add_argument("vault", type=Path, help="path to the vault root directory")
    ap.add_argument("--context", type=Path, default=None,
                    help="path to context.jsonld (default: <vault>/context.jsonld)")
    ap.add_argument("--out-dir", type=Path, default=Path("site"),
                    help="directory to write the HTML site to (default: site)")
    ap.add_argument("--title", default=None, help="site title (default: the vault's directory name)")
    args = ap.parse_args()

    disable_network()

    vault: Path = args.vault
    if not vault.is_dir():
        print(f"error: vault not found at {vault}", file=sys.stderr)
        return 1
    vault_root = vault.resolve()

    warnings: list[str] = []
    context_path = args.context or (vault / "context.jsonld")
    if context_path.exists():
        ctx = load_context(context_path, warnings)
    else:
        warnings.append(f"no context at {context_path} — rendering without a composed "
                        f"@context: wiki links still resolve by file name, but @id/CURIE "
                        f"values render unlinked")
        ctx = Context({})

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_root = out_dir.resolve()

    def write(rel_path: Path, content: str) -> None:
        dest = (out_dir / rel_path).resolve()
        if not within_root(dest, out_root):
            warnings.append(f"refused to write outside --out-dir: {rel_path}")
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")

    site_title = args.title or vault.name

    # ---- Pass 1: discover every note (symlinks and anything outside the
    # vault tree are refused, same containment rule as vault_to_rdf.py).
    # Dot-directories (.git, .venv, .obsidian, ...) are never vault content —
    # rglob would otherwise walk into a checked-in virtualenv and publish a
    # dependency's own bundled docs as if they were notes.
    discovered = []
    for path in sorted(vault.rglob("*.md")):
        rel_parts = path.relative_to(vault).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        if path.is_symlink() or not within_root(path, vault_root):
            warnings.append(f"{path.relative_to(vault)} is a symlink or resolves "
                            f"outside the vault — skipped")
            continue
        fm = parse_frontmatter(path)
        if fm is not None:
            fm = canonical_keywords(fm, ctx)
        layer, _expected = locate(path, vault)
        body = read_note_body(path)
        if body is None:
            continue
        discovered.append((path, fm, layer, body))

    # ---- Pass 2: mint identities and index every note (schema included) so
    # a link resolves consistently whether or not its target gets a page.
    index = NoteIndex(vault=vault, ctx=ctx, warnings=warnings)
    for path, fm, layer, _body in discovered:
        index.register(path, fm, layer)

    # README.md at the vault root becomes the landing page's own content
    # instead of also getting a separate, near-duplicate README.html.
    readme_rel = Path("README")
    data_notes = [(p, fm, b) for p, fm, layer, b in discovered if layer == "data"]
    schema_count = sum(1 for _p, _fm, layer, _b in discovered if layer == "schema")

    rendered = []       # dicts, one per rendered page
    backlinks: dict[Path, list[tuple[str, Path]]] = {}
    search_entries = []

    for path, fm, body in data_notes:
        rel = Path(path.relative_to(vault).with_suffix("").as_posix())
        fallback_title = path.stem
        title, body_rest = extract_title(body, fallback_title)
        body_html = _MD.render(body_rest)

        tags: list[str] = []
        type_links: list[ResolvedLink] = []
        rows: list[tuple[str, list[ResolvedLink]]] = []
        if fm:
            for key, raw in fm.items():
                if key == "@id":
                    continue
                if key == "@type":
                    type_links = [index.resolve(v) for v in type_values(fm)]
                    continue
                if key in HOST_KEYS:
                    # host-editor affordances, not triples (SPEC §4.3) — `tags`
                    # is still worth surfacing as reader-facing navigation.
                    if key == "tags":
                        values = raw if isinstance(raw, list) else [raw]
                        tags = [str(v) for v in values]
                    continue
                values = raw if isinstance(raw, list) else [raw]
                rows.append((key, [index.resolve(v) for v in values]))

        for _label, links in rows + ([("type", type_links)] if type_links else []):
            for rl in links:
                if rl.kind == "page":
                    backlinks.setdefault(canon_rel(rl.target_rel), []).append((title, rel))

        identity = index.iri_of.get(path)

        rendered.append({
            "rel": rel, "path": path, "title": title, "body_html": body_html,
            "tags": tags, "type_links": type_links, "rows": rows, "identity": identity,
        })
        search_entries.append({
            "url": canon_rel(rel).with_suffix(".html").as_posix(),
            "title": title,
            "excerpt": plain_excerpt(body_html),
            "tags": tags,
        })

    # The vault root's README.md supplies the landing page's content; it does
    # not also get a separate, near-duplicate page or sidebar entry.
    nav_pages = [(r["title"], r["rel"]) for r in rendered if r["rel"] != readme_rel]
    tree = build_tree(nav_pages)
    search_json = json.dumps(search_entries, ensure_ascii=False).replace("</", "<\\/")

    def render_page(current_rel: Path, title: str, meta_html: str, body_html: str) -> str:
        root = root_prefix(current_rel)
        back = backlinks.get(current_rel, [])
        back_html = ""
        if back:
            items = "".join(
                f'<li><a href="{esc(relative_url(current_rel, src_rel))}">{esc(src_title)}</a></li>'
                for src_title, src_rel in sorted(set(back), key=lambda t: t[0].lower())
            )
            back_html = f'<div class="vl-backlinks"><h2>Linked from</h2><ul>{items}</ul></div>'
        return PAGE_TEMPLATE.substitute(
            page_title=esc(title), site_title=esc(site_title), site_title_esc=esc(site_title),
            root=root, nav_html=build_nav_html(tree, current_rel),
            meta_html=meta_html, body_html=body_html, backlinks_html=back_html,
            search_index_json=search_json,
        )

    for note in rendered:
        if note["rel"] == readme_rel:
            continue  # rendered as index.html below, not README.html
        meta_rows = []
        if note["identity"]:
            meta_rows.append(f"<tr><th>URI</th><td><code class='vl-iri'>{esc(note['identity'])}</code></td></tr>")
        if note["type_links"]:
            meta_rows.append(
                f"<tr><th>Type</th><td>{', '.join(link_html(rl, note['rel']) for rl in note['type_links'])}</td></tr>")
        for label, links in note["rows"]:
            meta_rows.append(
                f"<tr><th>{esc(label)}</th><td>{', '.join(link_html(rl, note['rel']) for rl in links)}</td></tr>")
        if note["tags"]:
            badges = "".join(f"<span>{esc(t)}</span>" for t in note["tags"])
            meta_rows.append(f"<tr><th>Tags</th><td class='vl-tags'>{badges}</td></tr>")
        meta_html = f"<table class='vl-meta'>{''.join(meta_rows)}</table>" if meta_rows else ""
        html = render_page(note["rel"], note["title"], meta_html, note["body_html"])
        write(note["rel"].with_suffix(".html"), html)

    # ---- Landing page: the vault root README.md's content if present,
    # otherwise just the nav tree.
    readme_note = next((n for n in rendered if n["rel"] == readme_rel), None)
    if readme_note:
        index_body = readme_note["body_html"]
        index_meta = ""
        index_title = readme_note["title"]
    else:
        index_body = "<p>Select a note from the sidebar, or search above.</p>"
        index_meta = ""
        index_title = site_title
    write(Path("index.html"), render_page(Path("index"), index_title, index_meta, index_body))

    # ---- Static assets.
    write(Path("_static/style.css"), STATIC_CSS)
    write(Path("_static/search.js"), STATIC_JS)

    print(f"rendered {len(rendered)} note(s) -> {out_dir}/")
    if schema_count:
        print(f"skipped {schema_count} schema-layer note(s) under Ontologies/ or Vocabularies/ "
              f"(not rendered; links to them show as unlinked text)")
    if warnings:
        print("\nwarnings:", file=sys.stderr)
        for w in dict.fromkeys(warnings):
            print(f"  - {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
