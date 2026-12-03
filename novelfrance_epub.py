#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
novelfrance_epub.py
===================

Télécharge un web novel depuis https://novelfrance.fr/ et le convertit en EPUB
propre (mise en page soignée, sommaire, couverture, un fichier par chapitre).

Aucune dépendance externe : Python 3.8+ et sa bibliothèque standard suffisent.
(Pillow est utilisé *si* il est installé, uniquement pour convertir la
couverture .webp en .jpg ; sinon la couverture .webp est conservée telle quelle.)

Utilisation rapide
------------------
    # mode interactif : le script demande l'URL puis le nombre de chapitres
    python3 novelfrance_epub.py

    # un novel précis, les 25 premiers chapitres
    python3 novelfrance_epub.py https://novelfrance.fr/novel/criminal-territory -n 25

    # chapitres 10 à 40
    python3 novelfrance_epub.py criminal-territory --start 10 --end 40

    # tout le novel, avec un fichier de sortie imposé
    python3 novelfrance_epub.py https://novelfrance.fr/novel/l-eveil-du-monde --all \
        -o "L'Eveil du Monde.epub"

    # juste voir la liste des chapitres (sans rien télécharger)
    python3 novelfrance_epub.py criminal-territory --toc

Options principales
-------------------
    -n, --chapters N     nombre de chapitres à télécharger (à partir de --start)
    --start N            premier chapitre (défaut : 1)
    --end N              dernier chapitre inclus (prioritaire sur -n)
    --all                tous les chapitres disponibles
    -o, --output FILE    chemin du fichier .epub final
    --outdir DIR         dossier de sortie (défaut : ./epub)
    --delay SEC          pause entre deux requêtes (défaut : 1.0 s, sois courtois)
    --cache DIR          dossier de cache HTML (défaut : ./.nf_cache) -> reprise
    --no-images          ne pas inclure les illustrations des chapitres
    --no-cover           ne pas inclure la couverture
    --no-typography      désactiver les retouches typographiques françaises
    --title / --author   forcer les métadonnées
    -y, --yes            ne jamais poser de question (mode non interactif)
    -q, --quiet          sortie minimale

Le script est idempotent : les pages déjà téléchargées sont mises en cache, donc
relancer la même commande reprend là où elle s'était arrêtée.
"""

from __future__ import annotations

import argparse
import html as html_mod
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser

BASE = "https://novelfrance.fr"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# 1. Mini DOM (analyseur HTML tolérant, sans dépendance)
# ---------------------------------------------------------------------------

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "source", "track", "wbr",
}


class Node:
    """Nœud d'un mini DOM : un tag, ses attributs, ses enfants (nœuds ou texte)."""

    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict | None = None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list = []
        self.parent: Node | None = None

    # -- commodités ---------------------------------------------------------
    @property
    def classes(self) -> str:
        return self.attrs.get("class", "") or ""

    def has_class(self, name: str) -> bool:
        return name in self.classes.split()

    def text(self) -> str:
        out = []
        for child in self.children:
            if isinstance(child, str):
                out.append(child)
            else:
                out.append(child.text())
        return "".join(out)

    def iter(self):
        """Parcours en profondeur (document order)."""
        for child in self.children:
            if isinstance(child, Node):
                yield child
                yield from child.iter()

    def find(self, tag: str | None = None, cls: str | None = None) -> "Node | None":
        for node in self.iter():
            if tag and node.tag != tag:
                continue
            if cls and not node.has_class(cls):
                continue
            return node
        return None

    def find_all(self, tag: str | None = None, cls: str | None = None):
        for node in self.iter():
            if tag and node.tag != tag:
                continue
            if cls and not node.has_class(cls):
                continue
            yield node


class DomParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self._stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {k: (v or "") for k, v in attrs})
        node.parent = self._stack[-1]
        self._stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, {k: (v or "") for k, v in attrs})
        node.parent = self._stack[-1]
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data):
        self._stack[-1].children.append(data)


def parse_html(raw: str) -> Node:
    parser = DomParser()
    parser.feed(raw)
    parser.close()
    return parser.root


# ---------------------------------------------------------------------------
# 2. Réseau
# ---------------------------------------------------------------------------


class Fetcher:
    """Téléchargement poli : cache disque, temporisation, reprises automatiques."""

    def __init__(self, cache_dir: str, delay: float = 1.0, verbose: bool = True):
        self.cache_dir = cache_dir
        self.delay = max(0.0, delay)
        self.verbose = verbose
        self._last_request = 0.0
        os.makedirs(self.cache_dir, exist_ok=True)

    # -- cache --------------------------------------------------------------
    def _cache_path(self, url: str) -> str:
        key = re.sub(r"[^a-zA-Z0-9]+", "_", url)[-150:]
        return os.path.join(self.cache_dir, key + ".html")

    def _throttle(self):
        wait = self.delay - (time.time() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.time()

    def get(self, url: str, use_cache: bool = True, binary: bool = False) -> bytes:
        path = self._cache_path(url)
        if use_cache and not binary and os.path.exists(path):
            with open(path, "rb") as fh:
                return fh.read()

        last_error = None
        for attempt in range(4):
            self._throttle()
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": "text/html,application/xhtml+xml,image/webp,*/*",
                    "Accept-Language": "fr-FR,fr;q=0.9",
                    "Referer": BASE + "/",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=45) as response:
                    data = response.read()
                if not binary:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "wb") as fh:
                        fh.write(data)
                return data
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code in (429, 500, 502, 503, 504):
                    time.sleep(2 + attempt * 3)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = exc
                time.sleep(2 + attempt * 3)
        raise RuntimeError(f"Échec du téléchargement de {url} : {last_error}")

    def get_text(self, url: str, use_cache: bool = True) -> str:
        return self.get(url, use_cache=use_cache).decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 3. Lecture des métadonnées et du sommaire
# ---------------------------------------------------------------------------

SLUG_RE = re.compile(r"/novel/([^/?#]+)")


def normalize_target(target: str) -> tuple[str, str]:
    """Retourne (slug, url_du_novel) à partir d'une URL, d'un slug, etc."""
    target = target.strip()
    if target.startswith("http"):
        match = SLUG_RE.search(target)
        if not match:
            raise SystemExit(f"URL non reconnue : {target}\n"
                             f"Attendu : {BASE}/novel/<slug>")
        slug = match.group(1)
    else:
        slug = target.strip("/")
        if "/novel/" in slug:
            slug = slug.split("/novel/")[-1]
        slug = slug.split("/")[0].split("?")[0]
    return slug, f"{BASE}/novel/{slug}"


def to_int(text: str) -> int | None:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else None


def read_novel_meta(raw_html: str, slug: str, url: str) -> dict:
    """Titre, auteur, couverture, résumé, nombre de chapitres."""
    root = parse_html(raw_html)

    title = None
    h1 = root.find("h1")
    if h1:
        title = clean_space(h1.text())
    if not title:
        m = re.search(r"<title>(.*?)</title>", raw_html, re.S)
        if m:
            title = clean_space(re.sub(r"\s*[|–-]\s*NovelFrance.*$", "", m.group(1)))

    # Auteur : premier lien vers /auteur/<slug>
    author = None
    for node in root.find_all("a"):
        href = node.attrs.get("href", "")
        if "/auteur/" in href:
            author = clean_space(node.text())
            if author:
                break

    # Couverture et résumé via les balises meta (plus fiables)
    cover = None
    description = None
    for node in root.find_all("meta"):
        prop = (node.attrs.get("property") or node.attrs.get("name") or "").lower()
        content = node.attrs.get("content", "")
        if prop == "og:image" and content and not cover:
            cover = content
        elif prop == "og:description" and content and not description:
            description = content
        elif prop == "book:author" and content and not author:
            author = clean_space(content)

    # Nombre de chapitres : "161 chapitres disponibles", "161Chapitres", etc.
    total = None
    for pattern in (
        r"(\d[\d\s\u202f\u00a0]*)\s*chapitres?\s+disponibles",
        r"(\d[\d\s\u202f\u00a0]*)\s*Chapitres",
    ):
        m = re.search(pattern, raw_html)
        if m:
            total = to_int(m.group(1))
            if total:
                break
    # Repli : numéro de chapitre max vu dans le sommaire
    if not total:
        numbers = [int(n) for n in re.findall(r"/chapter-(\d+)", raw_html)]
        if numbers:
            total = max(numbers)

    # Liste des chapitres affichés sur la page (les ~50 plus récents)
    listed = []
    for node in root.find_all("a"):
        href = node.attrs.get("href", "")
        m = re.search(r"/chapter-(\d+)$", href)
        if not m:
            continue
        number = int(m.group(1))
        number_node = node.find("span", "font-data")
        label = None
        for span in node.find_all("span"):
            if span.has_class("block") and span.has_class("truncate"):
                label = clean_space(span.text())
                break
        if label:
            listed.append({"number": number, "title": label})
    # dédoublonnage en gardant l'ordre
    seen, unique = set(), []
    for item in listed:
        if item["number"] in seen:
            continue
        seen.add(item["number"])
        unique.append(item)

    return {
        "slug": slug,
        "url": url,
        "title": title or slug.replace("-", " ").title(),
        "author": author or "",
        "cover": cover,
        "description": description or "",
        "total_chapters": total or 0,
        "listed_chapters": unique,
    }


# ---------------------------------------------------------------------------
# 4. Extraction du texte d'un chapitre
# ---------------------------------------------------------------------------

BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "figure",
              "hr", "ul", "ol", "li", "div", "pre"}
SKIP_TAGS = {"button", "svg", "path", "script", "style", "noscript", "input",
             "form", "select", "textarea", "iframe"}
SKIP_CLASSES = {"para-action", "para-actions", "sr-only"}


def clean_space(text: str) -> str:
    text = text.replace("\u00a0", " ").replace("\u202f", " ").replace("\u200b", "")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()


def collapse_spaces(text: str) -> str:
    """Réduit chaque suite de blancs à un seul espace, sans rogner les bords.

    Contrairement à clean_space, les espaces de début et de fin sont conservés :
    ce sont eux qui séparent un mot d'une balise inline voisine.
    """
    text = text.replace("\u00a0", " ").replace("\u202f", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", text)


# Entités HTML (&amp;, &lt;, &gt;, &#039;…) : elles doivent rester intactes.
# Le groupe capturant englobe toute l'entité pour que re.split la conserve.
ENTITY_RE = re.compile(
    r"(&[a-zA-Z][a-zA-Z0-9]*;|&#[0-9]+;|&#[xX][0-9a-fA-F]+;)")


def french_typography(text: str) -> str:
    """Retouches typographiques françaises (insécables, ellipse).

    Les entités HTML sont mises de côté pendant les retouches : insérer une
    insécable avant leur « ; » les casserait et rendrait l'EPUB illisible.
    """
    chunks = ENTITY_RE.split(text)  # indices impairs = entités
    for index in range(0, len(chunks), 2):
        chunk = chunks[index]
        chunk = chunk.replace("...", "…")
        chunk = re.sub(r"[ \u00a0]?([;:!?»])", "\u00a0\\1", chunk)
        chunk = re.sub(r"«[ \u00a0]?", "«\u00a0", chunk)
        chunks[index] = chunk
    return "".join(chunks)


def inline_html(node: Node, typography: bool = True, strip: bool = True) -> str:
    """Sérialise les enfants d'un nœud en HTML inline propre (em, strong, br…).

    Les espaces qui entourent une balise inline sont conservés : « avec <em>un
    mot</em> et » doit rester lisible, et non devenir « avec<em>un mot</em>et ».
    `strip` ne rogne le résultat qu'au niveau le plus haut (paragraphe, titre,
    élément de liste…), pas lors des appels récursifs.
    """
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, str):
            parts.append(html_mod.escape(collapse_spaces(child), quote=False))
            continue
        tag = child.tag
        if tag in SKIP_TAGS:
            continue
        if any(child.has_class(c) for c in SKIP_CLASSES):
            continue
        if tag == "br":
            parts.append("<br/>")
            continue
        inner = inline_html(child, typography, strip=False)
        if not inner.strip():
            if inner:  # uniquement des espaces : on en garde un seul
                parts.append(" ")
            continue
        if tag in ("em", "i"):
            parts.append(f"<em>{inner}</em>")
        elif tag in ("strong", "b"):
            parts.append(f"<strong>{inner}</strong>")
        elif tag == "sup":
            parts.append(f"<sup>{inner}</sup>")
        elif tag == "sub":
            parts.append(f"<sub>{inner}</sub>")
        elif tag == "code":
            parts.append(f"<code>{inner}</code>")
        else:
            parts.append(inner)
    text = "".join(parts)
    text = re.sub(r"\s{2,}", " ", text)
    if strip:
        text = text.strip()
    if typography:
        text = french_typography(text)
    return text


def image_url(src: str) -> str:
    """Résout les URL /_next/image?url=… vers l'image réelle."""
    if not src:
        return ""
    if src.startswith("data:"):
        return ""
    src = html_mod.unescape(src)
    if src.startswith("/_next/image"):
        query = urllib.parse.urlparse(src).query
        real = urllib.parse.parse_qs(query).get("url", [""])[0]
        if real:
            src = real
    return urllib.parse.urljoin(BASE + "/", src)


def extract_blocks(content: Node, typography: bool = True) -> list[dict]:
    """Transforme div.chapter-content en liste de blocs {type, html|src}.

    Particularité du site : les sous-titres (<h3>), les citations (<blockquote>)
    et parfois les illustrations sont *imbriqués dans* un <p>. On découpe donc
    chaque conteneur en séquences : un texte inline devient un paragraphe, un
    élément de bloc est traité séparément. Rien n'est perdu, rien n'est écrasé.
    """
    blocks: list[dict] = []
    BLOCKY = {"h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "figure",
              "ul", "ol", "hr", "pre"}
    CONTAINERS = {"div", "section", "article", "main", "aside", "header",
                  "footer", "nav", "table", "tbody", "tr", "td"}

    def skipped(node: Node) -> bool:
        if node.tag in SKIP_TAGS:
            return True
        if any(node.has_class(c) for c in SKIP_CLASSES):
            return True
        # conteneurs dupliqués (image floutée « spoiler »), décorations
        if node.attrs.get("aria-hidden") == "true" and node.tag in ("div", "span"):
            return True
        return False

    def emit_paragraph(nodes: list) -> None:
        if not nodes:
            return
        fake = Node("p")
        fake.children = list(nodes)
        text = inline_html(fake, typography)
        if text and not re.fullmatch(r"[\d\s]{1,3}", text):
            blocks.append({"type": "p", "html": text})

    def handle_block(node: Node) -> None:
        tag = node.tag

        if tag == "figure":
            caption = ""
            figcap = node.find("figcaption")
            if figcap:
                caption = inline_html(figcap, typography)
            imgs = list(node.find_all("img"))
            if imgs:
                src = image_url(imgs[0].attrs.get("src", ""))
                if src:
                    blocks.append({"type": "image", "src": src,
                                   "caption": caption})
            return

        if tag == "hr":
            blocks.append({"type": "hr"})
            return

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            html = inline_html(node, typography)
            if html:
                blocks.append({"type": "heading", "html": html,
                               "level": int(tag[1])})
            return

        if tag == "blockquote":
            paragraphs = [inline_html(p, typography) for p in node.find_all("p")]
            paragraphs = [p for p in paragraphs if p]
            if not paragraphs:
                only = inline_html(node, typography)
                paragraphs = [only] if only else []
            if paragraphs:
                blocks.append({"type": "blockquote", "paragraphs": paragraphs})
            return

        if tag in ("ul", "ol"):
            items = [inline_html(li, typography) for li in node.find_all("li")]
            items = [i for i in items if i]
            if items:
                blocks.append({"type": "list", "ordered": tag == "ol",
                               "items": items})
            return

        if tag == "pre":
            text = node.text()
            if text.strip():
                blocks.append({"type": "pre", "text": text})
            return

        # <p> ou <div> : on redescend, le contenu peut être mixte
        walk(node)

    def walk(node: Node) -> None:
        buffer: list = []
        for child in node.children:
            if isinstance(child, str):
                buffer.append(child)
                continue
            if skipped(child):
                continue
            if child.tag in CONTAINERS:
                emit_paragraph(buffer)
                buffer = []
                walk(child)
            elif child.tag in BLOCKY or child.tag == "p":
                emit_paragraph(buffer)
                buffer = []
                handle_block(child)
            elif child.tag == "img":
                emit_paragraph(buffer)
                buffer = []
                src = image_url(child.attrs.get("src", ""))
                if src:
                    blocks.append({"type": "image", "src": src, "caption": ""})
            else:
                buffer.append(child)
        emit_paragraph(buffer)

    walk(content)
    return blocks


CHAPTER_NUMBER_RE = re.compile(r"Chapitre\s*(\d+)", re.I)


def extract_chapter(raw_html: str, url: str, typography: bool = True) -> dict:
    root = parse_html(raw_html)

    # Détection d'une page "chapitre introuvable"
    page_title = ""
    title_node = root.find("title")
    if title_node:
        page_title = clean_space(title_node.text())
    if "introuvable" in page_title.lower():
        return {"ok": False, "reason": "chapitre introuvable"}

    content = root.find("div", "chapter-content")
    if content is None:
        return {"ok": False, "reason": "contenu introuvable"}

    # Titre du chapitre : <h1> de l'article
    heading = None
    for h1 in root.find_all("h1"):
        text = clean_space(h1.text())
        if text and "NovelFrance" not in text:
            heading = text
            break

    # Numéro : badge "Chapitre <span>12</span>"
    number = None
    for node in root.find_all("span"):
        text = clean_space(node.text())
        m = CHAPTER_NUMBER_RE.search(text)
        if m and len(text) < 24:
            number = int(m.group(1))
            break
    if number is None:
        m = re.search(r"/chapter-(\d+)", url)
        number = int(m.group(1)) if m else None

    # Lien "Suivant"
    next_url = None
    for node in root.find_all("a"):
        href = node.attrs.get("href", "")
        if not re.search(r"/chapter-\d+", href):
            continue
        label = clean_space(node.text()).lower()
        aria = node.attrs.get("aria-label", "").lower()
        if label.startswith("suivant") or "suivant" in aria:
            next_url = urllib.parse.urljoin(url, href)
            break

    blocks = extract_blocks(content, typography)
    chars = sum(len(b.get("html", "")) + sum(len(p) for p in b.get("paragraphs", []))
                for b in blocks)

    return {
        "ok": True,
        "number": number,
        "title": heading or f"Chapitre {number}",
        "blocks": blocks,
        "next": next_url,
        "chars": chars,
    }


# ---------------------------------------------------------------------------
# 5. Fabrique EPUB 3 (sans dépendance)
# ---------------------------------------------------------------------------

CSS = """@charset "utf-8";

@page { margin: 1.1em 1.1em 1.4em 1.1em; }

html { font-size: 100%; }

body {
  font-family: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia,
               "Times New Roman", serif;
  line-height: 1.55;
  text-align: justify;
  -webkit-hyphens: auto;
  hyphens: auto;
  margin: 0;
  padding: 0;
  color: #1b1b1b;
  widows: 2;
  orphans: 2;
}

/* ---------- page de chapitre ---------- */
section.chapter { page-break-before: always; break-before: page; }

header.chapter-head {
  margin: 0 0 2.2em 0;
  padding-bottom: 0.9em;
  text-align: center;
  border-bottom: 1px solid #d8d2c8;
}

.chapter-number {
  display: block;
  font-family: "Gill Sans", "Avenir Next", "Helvetica Neue", sans-serif;
  font-size: 0.72em;
  letter-spacing: 0.22em;
  text-transform: uppercase;
  color: #8a7f6d;
  margin-bottom: 0.7em;
}

h1.chapter-title {
  font-size: 1.42em;
  line-height: 1.25;
  font-weight: 600;
  margin: 0;
  color: #111;
  text-align: center;
  font-style: normal;
}

/* ---------- corps du texte ---------- */
p {
  margin: 0;
  text-indent: 1.4em;
}

p.first, .first-indent-none { text-indent: 0; }

/* lettrine discrète sur le premier paragraphe */
p.first::first-letter {
  font-size: 2.6em;
  line-height: 0.9;
  float: left;
  padding: 0.06em 0.09em 0 0;
  color: #7a2f2f;
  font-weight: 600;
}

h2, h3, h4 {
  font-family: "Gill Sans", "Avenir Next", "Helvetica Neue", sans-serif;
  text-align: center;
  font-weight: 600;
  page-break-after: avoid;
  break-after: avoid;
}

h2 { font-size: 1.15em; margin: 1.8em 0 0.9em; }
h3 { font-size: 1em; font-style: italic; font-weight: 500;
     margin: 1.7em 0 0.8em; letter-spacing: 0.02em; }
h4 { font-size: 0.95em; margin: 1.5em 0 0.7em; }

blockquote {
  margin: 1.2em 1.6em;
  padding: 0.1em 0 0.1em 0.9em;
  border-left: 2px solid #cdc4b6;
  font-style: italic;
  color: #333;
}

blockquote p { text-indent: 0; }

ul, ol { margin: 1em 1.4em; padding: 0; }
li { margin: 0.35em 0; }

pre {
  font-family: "SF Mono", Menlo, Consolas, monospace;
  font-size: 0.82em;
  white-space: pre-wrap;
  margin: 1em 1.2em;
  padding: 0.6em 0.8em;
  background: #f4f1ec;
  border-radius: 3px;
}

hr {
  border: 0;
  margin: 1.6em auto;
  width: 30%;
  border-top: 1px solid #cdc4b6;
  text-align: center;
}

figure { margin: 1.5em 0; text-align: center; page-break-inside: avoid; }
figure img { max-width: 100%; height: auto; }
figcaption {
  font-size: 0.82em;
  color: #6c6355;
  margin-top: 0.5em;
  text-align: center;
  font-style: italic;
}

/* ---------- pages liminaires ---------- */
.cover-page { margin: 0; padding: 0; text-align: center; }
.cover-page img { max-width: 100%; max-height: 100%; }

.titlepage { text-align: center; margin-top: 22%; }
.titlepage .booktitle {
  font-size: 2em;
  line-height: 1.2;
  font-weight: 600;
  margin: 0 0 0.6em;
}
.titlepage .bookauthor {
  font-family: "Gill Sans", "Avenir Next", "Helvetica Neue", sans-serif;
  font-size: 1em;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: #7a7160;
}
.titlepage .rule {
  width: 22%;
  margin: 2em auto;
  border-top: 1px solid #cdc4b6;
}
.titlepage .source { font-size: 0.8em; color: #8a8272; margin-top: 1.6em; }

.synopsis { margin: 0 auto; max-width: 34em; }
.synopsis h2 { text-align: center; font-size: 1em; letter-spacing: 0.18em;
               text-transform: uppercase; color: #8a7f6d; }
.synopsis p { text-indent: 0; margin-bottom: 0.9em; }

nav[epub|type~="toc"] ol { list-style: none; padding-left: 0; margin: 0; }
nav[epub|type~="toc"] li { margin: 0.55em 0; }
nav[epub|type~="toc"] a { text-decoration: none; color: #1b1b1b; }
nav[epub|type~="toc"] .toc-num {
  display: inline-block;
  min-width: 2.4em;
  color: #8a7f6d;
  font-family: "Gill Sans", "Avenir Next", "Helvetica Neue", sans-serif;
  font-size: 0.85em;
}

.colophon { text-align: center; font-size: 0.85em; color: #6c6355;
            margin-top: 20%; }
.colophon p { text-indent: 0; }
"""


def xhtml_page(title: str, body: str, css_path: str = "../css/style.css",
               epub_ns: bool = True) -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml"
      xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="fr" lang="fr">
<head>
  <meta charset="utf-8"/>
  <title>{html_mod.escape(title)}</title>
  <link rel="stylesheet" type="text/css" href="{css_path}"/>
</head>
<body>
{body}
</body>
</html>
"""


def esc(text: str) -> str:
    return html_mod.escape(text, quote=False)


class EpubBuilder:
    def __init__(self, meta: dict, language: str = "fr"):
        self.meta = meta
        self.language = language
        self.uid = "urn:uuid:" + str(uuid.uuid4())
        self.items: list[dict] = []      # manifest
        self.spine: list[str] = []
        self.images: list[dict] = []     # {path, href, media_type, data, cover}
        self.chapters: list[dict] = []   # {number, title, href, filename}
        self._files: dict[str, bytes] = {}
        self._img_seq = 0

    # -- ajout de fichiers --------------------------------------------------
    def add_file(self, path: str, data: bytes):
        self._files[path] = data

    def add_image(self, data: bytes, extension: str, media_type: str,
                  cover: bool = False) -> str:
        self._img_seq += 1
        filename = ("cover" if cover else f"illu{self._img_seq:03d}") + extension
        path = f"OEBPS/images/{filename}"
        self._files[path] = data
        href = f"images/{filename}"
        self.items.append({"id": f"img{self._img_seq:03d}", "href": href,
                           "media_type": media_type,
                           "properties": "cover-image" if cover else ""})
        return href

    def add_document(self, filename: str, title: str, body: str,
                     in_spine: bool = True, properties: str = ""):
        path = f"OEBPS/text/{filename}"
        self.add_file(path, xhtml_page(title, body).encode("utf-8"))
        item_id = "x_" + re.sub(r"[^a-zA-Z0-9]+", "_", filename)
        self.items.append({"id": item_id, "href": f"text/{filename}",
                           "media_type": "application/xhtml+xml",
                           "properties": properties})
        if in_spine:
            self.spine.append(item_id)

    def add_chapter(self, number: int, title: str, blocks: list[dict],
                    images: dict[str, tuple[bytes, str, str]]):
        filename = f"chap{number:04d}.xhtml"
        parts = ['<section class="chapter" epub:type="chapter">']
        parts.append('<header class="chapter-head">')
        parts.append(f'  <span class="chapter-number">Chapitre {number}</span>')
        parts.append(f'  <h1 class="chapter-title">{esc(title)}</h1>')
        parts.append("</header>")

        first_paragraph = True
        for block in blocks:
            kind = block["type"]
            if kind == "p":
                cls = ' class="first"' if first_paragraph else ""
                if first_paragraph:
                    first_paragraph = False
                parts.append(f"  <p{cls}>{block['html']}</p>")
            elif kind == "heading":
                level = block.get("level", 3)
                parts.append(f"  <h{level}>{block['html']}</h{level}>")
            elif kind == "blockquote":
                inner = "".join(f"<p>{p}</p>" for p in block["paragraphs"])
                parts.append(f"  <blockquote>{inner}</blockquote>")
            elif kind == "list":
                tag = "ol" if block.get("ordered") else "ul"
                items = "".join(f"<li>{i}</li>" for i in block["items"])
                parts.append(f"  <{tag}>{items}</{tag}>")
            elif kind == "pre":
                parts.append(f"  <pre>{esc(block['text'].strip())}</pre>")
            elif kind == "hr":
                parts.append("  <hr/>")
            elif kind == "image":
                src = block["src"]
                if src not in images:
                    continue
                data, extension, media_type = images[src]
                href = self.add_image(data, extension, media_type)
                caption = (f"<figcaption>{block['caption']}</figcaption>"
                           if block.get("caption") else "")
                parts.append(f'  <figure><img src="../{href}" alt=""/>'
                             f"{caption}</figure>")

        parts.append("</section>")
        self.add_document(filename, f"Chapitre {number} — {title}",
                          "\n".join(parts))
        self.chapters.append({"number": number, "title": title,
                              "filename": filename})

    # -- écriture -----------------------------------------------------------
    def write(self, output_path: str):
        meta = self.meta
        modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # --- nav.xhtml (sommaire EPUB3) ---
        entries = []
        for chapter in self.chapters:
            entries.append(
                f'<li><a href="text/{chapter["filename"]}">'
                f'<span class="toc-num">{chapter["number"]}.</span> '
                f'{esc(chapter["title"])}</a></li>'
            )
        nav_body = (
            '<nav epub:type="toc" id="toc">\n'
            "  <h1>Sommaire</h1>\n  <ol>\n    "
            + "\n    ".join(entries)
            + "\n  </ol>\n</nav>\n"
            f'<nav epub:type="landmarks" hidden="hidden">\n'
            f'  <ol>\n    <li><a epub:type="bodymatter" '
            f'href="text/{self.chapters[0]["filename"]}">Début du texte</a></li>\n'
            f"  </ol>\n</nav>"
        )
        self.add_file("OEBPS/nav.xhtml",
                      xhtml_page("Sommaire", nav_body,
                                 css_path="css/style.css").encode("utf-8"))
        self.items.append({"id": "nav", "href": "nav.xhtml",
                           "media_type": "application/xhtml+xml",
                           "properties": "nav"})

        # --- toc.ncx (compatibilité liseuses anciennes) ---
        points = []
        for order, chapter in enumerate(self.chapters, start=1):
            points.append(
                f'    <navPoint id="np{order}" playOrder="{order}">'
                f'<navLabel><text>Chapitre {chapter["number"]} — '
                f'{esc(chapter["title"])}</text></navLabel>'
                f'<content src="text/{chapter["filename"]}"/></navPoint>'
            )
        ncx = f"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="fr">
  <head>
    <meta name="dtb:uid" content="{self.uid}"/>
    <meta name="dtb:depth" content="1"/>
    <meta name="dtb:totalPageCount" content="0"/>
    <meta name="dtb:maxPageNumber" content="0"/>
  </head>
  <docTitle><text>{esc(meta["title"])}</text></docTitle>
  <navMap>
{chr(10).join(points)}
  </navMap>
</ncx>
"""
        self.add_file("OEBPS/toc.ncx", ncx.encode("utf-8"))
        self.items.append({"id": "ncx", "href": "toc.ncx",
                           "media_type": "application/x-dtbncx+xml"})
        self.items.append({"id": "css", "href": "css/style.css",
                           "media_type": "text/css"})

        # --- content.opf ---
        manifest = "\n".join(
            '    <item id="%s" href="%s" media-type="%s"%s/>' % (
                item["id"], item["href"], item["media_type"],
                f' properties="{item["properties"]}"'
                if item.get("properties") else "")
            for item in self.items
        )
        spine = "\n".join(f'    <itemref idref="{i}"/>' for i in self.spine)
        creator = ""
        if meta.get("author"):
            creator = f'    <dc:creator id="creator">{esc(meta["author"])}</dc:creator>\n'
        description = ""
        if meta.get("description"):
            description = (f'    <dc:description>{esc(meta["description"])}'
                           f"</dc:description>\n")
        opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0"
         unique-identifier="bookid" xml:lang="fr">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">{self.uid}</dc:identifier>
    <dc:title>{esc(meta["title"])}</dc:title>
    <dc:language>fr</dc:language>
{creator}{description}    <dc:source>{esc(meta.get("url", ""))}</dc:source>
    <meta property="dcterms:modified">{modified}</meta>
    <meta name="generator" content="novelfrance_epub.py"/>
  </metadata>
  <manifest>
{manifest}
  </manifest>
  <spine toc="ncx">
{spine}
  </spine>
</package>
"""
        self.add_file("OEBPS/content.opf", opf.encode("utf-8"))

        container = """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
        self.add_file("META-INF/container.xml", container.encode("utf-8"))
        self.add_file("OEBPS/css/style.css", CSS.encode("utf-8"))

        # --- écriture du zip (mimetype en premier, non compressé) ---
        os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)
        tmp_path = output_path + ".part"
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as archive:
            info = zipfile.ZipInfo("mimetype")
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, b"application/epub+zip")
            archive.writestr("META-INF/container.xml", self._files["META-INF/container.xml"])
            for path in sorted(self._files):
                if path == "META-INF/container.xml":
                    continue
                archive.writestr(path, self._files[path])
        os.replace(tmp_path, output_path)


def write_preview(path: str, chapter_filename: str, files: dict,
                  book_title: str) -> None:
    """Écrit un aperçu HTML autonome (CSS inline, images en data URI)."""
    import base64

    key = f"OEBPS/text/{chapter_filename}"
    page = files.get(key, b"").decode("utf-8")
    body = re.search(r"<body>(.*)</body>", page, re.S)
    content = body.group(1) if body else page

    def embed(match):
        src = match.group(1)
        image_key = "OEBPS/" + src.replace("../", "")
        data = files.get(image_key)
        if not data:
            return match.group(0)
        ext = os.path.splitext(image_key)[1].lstrip(".").lower()
        mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png",
                "webp": "webp", "gif": "gif"}.get(ext, "jpeg")
        return 'src="data:image/%s;base64,%s"' % (
            mime, base64.b64encode(data).decode("ascii"))

    content = re.sub(r'src="([^"]+)"', embed, content)
    wrapper = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8"/>
<title>Aperçu — %s</title>
<style>
%s
html, body { background: #e9e5dd; }
body { padding: 0; }
.paper {
  background: #fffdf8;
  max-width: 40em;
  margin: 2.5em auto;
  padding: 3em 3.2em 4em;
  box-shadow: 0 2px 30px rgba(0,0,0,.12);
  border-radius: 2px;
}
.preview-note {
  max-width: 40em; margin: 2em auto -1.5em; padding: 0.9em 1.2em;
  background: #fff8e6; border: 1px solid #e8d9ad; border-radius: 4px;
  font-family: -apple-system, "Segoe UI", Roboto, sans-serif; font-size: 13px;
  color: #6b5a2a; text-align: center;
}
</style>
</head>
<body>
<div class="preview-note">Aperçu de la mise en page EPUB — « %s »</div>
<div class="paper">
%s
</div>
</body>
</html>
""" % (html_mod.escape(book_title), CSS, html_mod.escape(book_title), content)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(wrapper)


# ---------------------------------------------------------------------------
# 6. Téléchargement et orchestration
# ---------------------------------------------------------------------------


def prepare_cover(fetcher: Fetcher, cover_url: str, verbose: bool) -> tuple | None:
    """Télécharge et convertit la couverture. Retourne (data, ext, mimetype) ou None."""
    if not cover_url:
        return None
    try:
        data = fetcher.get(cover_url, use_cache=False, binary=True)
    except Exception as exc:  # noqa: BLE001
        if verbose:
            print(f"  ! couverture ignorée ({exc})", file=sys.stderr)
        return None
    if len(data) < 800:
        return None
    try:  # conversion webp -> jpeg si Pillow est présent
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(data)) as image:
            image = image.convert("RGB")
            image.thumbnail((1400, 2100))
            buffer = BytesIO()
            image.save(buffer, format="JPEG", quality=88, optimize=True)
            return buffer.getvalue(), ".jpg", "image/jpeg"
    except Exception:  # Pillow absent ou format illisible
        lowered = cover_url.lower()
        if lowered.endswith(".png"):
            return data, ".png", "image/png"
        if lowered.endswith(".jpg") or lowered.endswith(".jpeg"):
            return data, ".jpg", "image/jpeg"
        return data, ".webp", "image/webp"


def prepare_chapter_images(fetcher: Fetcher, blocks: list[dict],
                           verbose: bool, enabled: bool) -> dict:
    """Télécharge les illustrations d'un chapitre. Retourne {src: (data, ext, mime)}."""
    if not enabled:
        return {}
    images = {}
    for block in blocks:
        if block["type"] != "image" or block["src"] in images:
            continue
        src = block["src"]
        try:
            data = fetcher.get(src, use_cache=False, binary=True)
        except Exception as exc:  # noqa: BLE001
            if verbose:
                print(f"    ! illustration ignorée ({exc})", file=sys.stderr)
            continue
        if len(data) < 1200:  # icônes, pixels de suivi…
            continue
        prepared = convert_image_bytes(data, src)
        if prepared:
            images[src] = prepared
    return images


def convert_image_bytes(data: bytes, source_url: str) -> tuple | None:
    """Normalise une image pour l'EPUB (jpeg/png/webp)."""
    lowered = source_url.lower().split("?")[0]
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(data)) as image:
            image = image.convert("RGB")
            if max(image.size) > 1600:
                image.thumbnail((1600, 1600))
            buffer = BytesIO()
            image.save(buffer, format="JPEG", quality=86, optimize=True)
            return buffer.getvalue(), ".jpg", "image/jpeg"
    except Exception:  # noqa: BLE001
        if lowered.endswith(".png"):
            return data, ".png", "image/png"
        if lowered.endswith((".jpg", ".jpeg")):
            return data, ".jpg", "image/jpeg"
        if lowered.endswith((".webp", ".webm")):
            return data, ".webp", "image/webp"
        return None


def human_size(num_bytes: int) -> str:
    for unit in ("o", "Ko", "Mo"):
        if num_bytes < 1024:
            return f"{num_bytes:.0f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} Go"


def slugify_filename(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE).strip()
    return re.sub(r"[\s_-]+", "-", text).lower()


def resolve_range(args, total: int) -> tuple[int, int]:
    """Détermine la plage [début, fin] de chapitres à télécharger."""
    start = max(1, args.start or 1)
    end = None
    if args.end:
        end = args.end
    elif args.chapters:
        end = start + args.chapters - 1
    elif args.all or total <= 0:
        end = total if total > 0 else start + 9999
    else:
        end = total

    if end < start:
        raise SystemExit(f"Plage invalide : de {start} à {end}")

    if total > 0:
        end = min(end, total)
    return start, end


def ask(prompt: str, default: str = "") -> str:
    if not sys.stdin.isatty():
        return default
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix} : ").strip()
    except EOFError:
        return default
    return answer or default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Télécharge un web novel de novelfrance.fr et le convertit en EPUB.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exemples :\n"
               "  python3 novelfrance_epub.py criminal-territory -n 20\n"
               "  python3 novelfrance_epub.py https://novelfrance.fr/novel/l-eveil-du-monde --all\n",
    )
    parser.add_argument("url", nargs="?", help="URL du novel (ou son slug)")
    parser.add_argument("-n", "--chapters", type=int, help="nombre de chapitres à récupérer")
    parser.add_argument("--start", type=int, default=1, help="premier chapitre (défaut : 1)")
    parser.add_argument("--end", type=int, help="dernier chapitre (inclus)")
    parser.add_argument("--all", action="store_true", help="tous les chapitres")
    parser.add_argument("-o", "--output", help="fichier .epub de sortie")
    parser.add_argument("--outdir", default="epub", help="dossier de sortie (défaut : epub)")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="pause entre requêtes en secondes (défaut : 1.0)")
    parser.add_argument("--cache", default=".nf_cache", help="dossier de cache HTML")
    parser.add_argument("--no-cache", action="store_true", help="ignorer le cache existant")
    parser.add_argument("--no-images", action="store_true", help="sans illustrations")
    parser.add_argument("--no-cover", action="store_true", help="sans couverture")
    parser.add_argument("--no-typography", action="store_true",
                        help="désactiver les retouches typographiques")
    parser.add_argument("--title", help="forcer le titre du livre")
    parser.add_argument("--author", help="forcer l'auteur")
    parser.add_argument("--preview", action="store_true",
                        help="écrire aussi un aperçu HTML de la mise en page")
    parser.add_argument("--toc", action="store_true",
                        help="afficher le sommaire du site et quitter")
    parser.add_argument("-y", "--yes", action="store_true", help="aucune question")
    parser.add_argument("-q", "--quiet", action="store_true", help="sortie minimale")
    args = parser.parse_args(argv)

    verbose = not args.quiet
    interactive = not args.yes and sys.stdin.isatty()

    # --- cible -------------------------------------------------------------
    target = args.url
    if not target:
        if interactive:
            print("NovelFrance → EPUB")
            target = ask("URL du novel (ex. https://novelfrance.fr/novel/criminal-territory)")
        if not target:
            parser.error("indique l'URL du novel (ou son slug)")
    slug, novel_url = normalize_target(target)

    fetcher = Fetcher(args.cache, delay=args.delay, verbose=verbose)
    if verbose:
        print(f"→ Lecture de {novel_url}")

    raw = fetcher.get_text(novel_url, use_cache=not args.no_cache)
    meta = read_novel_meta(raw, slug, novel_url)
    if args.title:
        meta["title"] = args.title
    if args.author:
        meta["author"] = args.author

    total = meta["total_chapters"]
    print(f"\n  {meta['title']}")
    if meta["author"]:
        print(f"  Auteur : {meta['author']}")
    print(f"  Chapitres disponibles : {total if total else 'inconnu'}")
    print(f"  Source : {novel_url}\n")

    if args.toc:
        for chapter in meta["listed_chapters"]:
            print(f"  {chapter['number']:>4}. {chapter['title']}")
        if meta["listed_chapters"] and total and total > len(meta["listed_chapters"]):
            print(f"  … ({total} chapitres au total, seuls les plus récents "
                  f"sont listés par le site)")
        return 0

    # --- plage de chapitres ------------------------------------------------
    if interactive and not (args.chapters or args.end or args.all):
        answer = ask("Combien de chapitres ? (Entrée = tous)", "tous")
        if answer.lower() not in ("tous", "all", ""):
            try:
                args.chapters = max(1, int(re.sub(r"[^\d]", "", answer) or 0))
            except ValueError:
                pass
        else:
            args.all = True

    start, end = resolve_range(args, total)
    if total and start > total:
        raise SystemExit(f"Le novel ne compte que {total} chapitres.")
    print(f"  Téléchargement des chapitres {start} à {end}…\n")

    # --- téléchargement ----------------------------------------------------
    builder = EpubBuilder(meta)
    typography = not args.no_typography
    cover = None if args.no_cover else prepare_cover(fetcher, meta.get("cover", ""), verbose)

    if cover:
        data, extension, media_type = cover
        href = builder.add_image(data, extension, media_type, cover=True)
        builder.add_document(
            "cover.xhtml", "Couverture",
            f'<div class="cover-page"><img src="../{href}" alt="{esc(meta["title"])}"/></div>',
        )

    # page de titre
    titlepage = ['<div class="titlepage">',
                 f'  <p class="booktitle">{esc(meta["title"])}</p>']
    if meta["author"]:
        titlepage.append(f'  <p class="bookauthor">{esc(meta["author"])}</p>')
    titlepage += ['  <div class="rule"></div>',
                  '  <p class="source">novelfrance.fr</p>', "</div>"]
    builder.add_document("titlepage.xhtml", meta["title"], "\n".join(titlepage))

    # résumé
    if meta["description"]:
        paragraphs = "".join(f"<p>{esc(p.strip())}</p>"
                             for p in meta["description"].split("\n") if p.strip())
        builder.add_document(
            "synopsis.xhtml", "Résumé",
            f'<div class="synopsis"><h2>Résumé</h2>{paragraphs}</div>',
        )

    # --- boucle chapitres --------------------------------------------------
    spine_before_chapters = len(builder.spine)
    chapter_url = f"{BASE}/novel/{slug}/chapter-{start}"
    downloaded = 0
    expected = end - start + 1
    started_at = time.time()
    number = start
    seen_urls = set()

    while downloaded < expected:
        if chapter_url in seen_urls:
            break
        seen_urls.add(chapter_url)
        if verbose:
            print(f"  [{downloaded + 1}/{expected}] chapitre {number}…", end=" ", flush=True)
        try:
            raw_chapter = fetcher.get_text(chapter_url, use_cache=not args.no_cache)
        except Exception as exc:  # noqa: BLE001
            print(f"\n  ✗ Échec pour {chapter_url} : {exc}")
            break

        chapter = extract_chapter(raw_chapter, chapter_url, typography)
        if not chapter["ok"]:
            if verbose:
                print(f"arrêt ({chapter['reason']})")
            break

        chapter_number = chapter["number"] or number
        number = chapter_number + 1
        images = prepare_chapter_images(fetcher, chapter["blocks"], verbose,
                                        not args.no_images)
        builder.add_chapter(chapter_number, chapter["title"], chapter["blocks"], images)
        downloaded += 1

        elapsed = time.time() - started_at
        rate = downloaded / elapsed if elapsed else 0
        remaining = (expected - downloaded) / rate if rate else 0
        if verbose:
            print(f"✔ « {chapter['title'][:48]} » ({chapter['chars']} car., "
                  f"reste ~{int(remaining)}s)")

        if downloaded >= expected:
            break

        # chapitre suivant : lien « Suivant » sinon incrément
        next_url = chapter.get("next")
        if not next_url:
            next_url = f"{BASE}/novel/{slug}/chapter-{chapter_number + 1}"
        chapter_url = next_url

    if not builder.chapters:
        raise SystemExit("Aucun chapitre récupéré. Vérifie l'URL et le numéro de départ.")

    # --- page de sommaire définitive --------------------------------------
    entries = "".join(
        f'<li><a href="{c["filename"]}"><span class="toc-num">{c["number"]}.</span> '
        f'{esc(c["title"])}</a></li>'
        for c in builder.chapters
    )
    builder.add_document(
        "tocpage.xhtml", "Sommaire",
        '<nav epub:type="toc" id="toc-inline"><h1>Sommaire</h1>'
        f"<ol>{entries}</ol></nav>",
    )
    # le sommaire doit se lire *avant* le premier chapitre
    toc_item = builder.spine.pop()
    builder.spine.insert(spine_before_chapters, toc_item)

    # --- colophon ----------------------------------------------------------
    builder.add_document(
        "colophon.xhtml", "À propos",
        '<div class="colophon">'
        f'<p>{esc(meta["title"])}</p>'
        f'<p>Texte publié sur novelfrance.fr</p>'
        f'<p>{esc(novel_url)}</p>'
        f'<p>EPUB généré le {datetime.now().strftime("%d/%m/%Y")}</p>'
        "</div>",
    )

    # --- sortie ------------------------------------------------------------
    os.makedirs(args.outdir, exist_ok=True)
    output = args.output or os.path.join(
        args.outdir,
        f"{slugify_filename(meta['title'])}_ch{start}-{builder.chapters[-1]['number']}.epub",
    )
    builder.write(output)
    if args.preview:
        preview_path = os.path.splitext(output)[0] + "_apercu.html"
        write_preview(preview_path, builder.chapters[0]["filename"],
                      builder._files, meta["title"])
        print(f"  Aperçu de mise en page : {preview_path}")
    size = os.path.getsize(output)
    print(f"\n✓ EPUB créé : {output}  ({human_size(size)}, "
          f"{len(builder.chapters)} chapitres)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrompu.", file=sys.stderr)
        sys.exit(130)
