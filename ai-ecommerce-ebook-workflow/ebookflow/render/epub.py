"""EPUB 3 (reflowable) with accessibility metadata (EPUB Accessibility 1.1 / WCAG 2.x AA claims), a navigation
document, alt text on every illustration and a linear reading order: cover, title, story pages, copyright.

Validation: structural checks here, plus EPUBCheck when Java and the ``epubcheck`` package are available (CI).
"""

from __future__ import annotations

import html
import io
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path

from PIL import Image

from ebookflow.render import BookSpec, Rendered

CSS = """body{font-family:sans-serif;margin:0 4%;line-height:1.5}
figure{margin:0;text-align:center}img{max-width:100%;height:auto}
p.story{font-size:1.4em;text-align:center;margin:1em 0}
h1{text-align:center;margin-top:30%}p.center{text-align:center}
.small{font-size:.8em}"""


def _xhtml(title: str, body: str, lang: str) -> str:
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<!DOCTYPE html>\n"
            f"<html xmlns=\"http://www.w3.org/1999/xhtml\" xmlns:epub=\"http://www.idpf.org/2007/ops\" "
            f"lang=\"{lang}\" xml:lang=\"{lang}\"><head><meta charset=\"UTF-8\"/><title>{html.escape(title)}</title>"
            f"<link rel=\"stylesheet\" type=\"text/css\" href=\"style.css\"/></head><body>{body}</body></html>")


def _web_image(png: bytes, max_px: int = 1400) -> bytes:
    img = Image.open(io.BytesIO(png)).convert("RGB")
    img.thumbnail((max_px, max_px))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85, optimize=True)
    return buf.getvalue()


def render_epub(spec: BookSpec) -> Rendered:
    e = html.escape
    lang = spec.language
    book_id = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, 'ebookflow:' + spec.story_id)}"
    files: dict[str, bytes] = {}
    manifest, spine = [], []

    def add(name: str, data: bytes, media: str, props: str = "", in_spine: bool = False) -> None:
        files[f"OEBPS/{name}"] = data
        item_id = name.replace("/", "_").replace(".", "_")
        manifest.append(f'<item id="{item_id}" href="{name}" media-type="{media}"{f" properties={chr(34)}{props}{chr(34)}" if props else ""}/>')
        if in_spine:
            spine.append(f'<itemref idref="{item_id}"/>')

    add("style.css", CSS.encode(), "text/css")
    add("images/cover.jpg", _web_image(spec.cover_png), "image/jpeg", "cover-image")
    add("cover.xhtml", _xhtml(spec.title, f'<section epub:type="cover"><figure><img src="images/cover.jpg" alt="'
                              f'{e("Cover of " + spec.title)}"/></figure></section>', lang).encode(),
        "application/xhtml+xml", in_spine=True)
    add("title.xhtml", _xhtml(spec.title, f'<section epub:type="titlepage"><h1>{e(spec.title)}</h1>'
                              f'<p class="center">{e(spec.subtitle)}</p><p class="center">{e(spec.byline)}</p>'
                              "</section>", lang).encode(), "application/xhtml+xml", in_spine=True)
    nav_items = ['<li><a href="cover.xhtml">Cover</a></li>', '<li><a href="title.xhtml">Title page</a></li>']
    for p in spec.pages:
        name = f"page{p.number:03d}.xhtml"
        add(f"images/p{p.number:03d}.jpg", _web_image(p.image_png), "image/jpeg")
        body = (f'<section epub:type="chapter" aria-label="Page {p.number}"><figure>'
                f'<img src="images/p{p.number:03d}.jpg" alt="{e(p.alt_text)}"/></figure>'
                f'<p class="story">{e(p.text)}</p></section>')
        add(name, _xhtml(f"{spec.title} — page {p.number}", body, lang).encode(), "application/xhtml+xml", in_spine=True)
        nav_items.append(f'<li><a href="{name}">Page {p.number}</a></li>')
    add("copyright.xhtml", _xhtml("Copyright", f'<section epub:type="copyright-page"><p class="small">'
                                  f'{e(spec.copyright_line)}</p><p class="small">{e(spec.ai_statement)}</p>'
                                  f'<p class="small">Published by {e(spec.imprint)}.</p></section>', lang).encode(),
        "application/xhtml+xml", in_spine=True)
    nav_items.append('<li><a href="copyright.xhtml">Copyright</a></li>')
    nav = (f'<nav epub:type="toc" id="toc"><h1>Contents</h1><ol>{"".join(nav_items)}</ol></nav>'
           '<nav epub:type="landmarks" hidden=""><ol><li><a epub:type="cover" href="cover.xhtml">Cover</a></li>'
           '<li><a epub:type="bodymatter" href="page001.xhtml">Start of story</a></li></ol></nav>')
    add("nav.xhtml", _xhtml("Contents", nav, lang).encode(), "application/xhtml+xml", "nav")

    a11y = "".join([
        '<meta property="schema:accessMode">textual</meta>',
        '<meta property="schema:accessMode">visual</meta>',
        '<meta property="schema:accessModeSufficient">textual,visual</meta>',
        '<meta property="schema:accessModeSufficient">textual</meta>',
        '<meta property="schema:accessibilityFeature">alternativeText</meta>',
        '<meta property="schema:accessibilityFeature">readingOrder</meta>',
        '<meta property="schema:accessibilityFeature">structuralNavigation</meta>',
        '<meta property="schema:accessibilityFeature">tableOfContents</meta>',
        '<meta property="schema:accessibilityHazard">none</meta>',
        '<meta property="schema:accessibilitySummary">Every illustration has a text description; the story text '
        'is real text in reading order.</meta>',
        '<link rel="dcterms:conformsTo" href="http://www.idpf.org/epub/a11y/accessibility-20170105.html#wcag-aa"/>',
    ])
    opf = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
           f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="{lang}">'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
           f'<dc:identifier id="bookid">{book_id}</dc:identifier><dc:title>{e(spec.title)}</dc:title>'
           f'<dc:language>{lang}</dc:language><dc:creator>{e(spec.byline)}</dc:creator>'
           f'<dc:publisher>{e(spec.imprint)}</dc:publisher><dc:description>{e(spec.synopsis)}</dc:description>'
           f'<dc:rights>{e(spec.copyright_line)}</dc:rights>'
           f'<meta property="dcterms:modified">{spec.modified}</meta>{a11y}</metadata>'
           f'<manifest>{"".join(manifest)}</manifest><spine>{"".join(spine)}</spine></package>')
    container = ('<?xml version="1.0" encoding="UTF-8"?><container version="1.0" '
                 'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                 '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                 '</rootfiles></container>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", container, compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/content.opf", opf, compress_type=zipfile.ZIP_DEFLATED)
        for name, data in files.items():
            z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    data = buf.getvalue()
    return Rendered(data, "application/epub+zip", ".epub", validate_epub(data, len(spec.pages)))


def validate_epub(data: bytes, expected_pages: int) -> dict:
    errors, warnings = [], []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        if not infos or infos[0].filename != "mimetype" or infos[0].compress_type != zipfile.ZIP_STORED:
            errors.append("mimetype must be the first, uncompressed entry")
        names = set(z.namelist())
        for required in ("META-INF/container.xml", "OEBPS/content.opf", "OEBPS/nav.xhtml"):
            if required not in names:
                errors.append(f"missing {required}")
        pages = sorted(n for n in names if n.startswith("OEBPS/page") and n.endswith(".xhtml"))
        if len(pages) != expected_pages:
            errors.append(f"{len(pages)} story pages, expected {expected_pages}")
        opf = z.read("OEBPS/content.opf").decode()
        if "schema:accessibilityFeature" not in opf:
            errors.append("accessibility metadata missing")
        spine_order = [p.split('idref="')[1].split('"')[0] for p in opf.split("<itemref")[1:]]
        story_order = [s for s in spine_order if s.startswith("page")]
        if story_order != sorted(story_order):
            errors.append("story pages are not in reading order")
        for n in pages:
            page = z.read(n).decode()
            if 'alt=""' in page or "alt=" not in page:
                errors.append(f"{n}: image without alt text")
    tool = "structural"
    result = run_epubcheck(data)
    if result is None:
        warnings.append("EPUBCheck was not available (needs Java): structural checks only")
    else:
        tool = "epubcheck"
        errors += result["errors"]
        warnings += result["warnings"]
    return {"ok": not errors, "errors": errors, "warnings": warnings, "tool": tool}


def run_epubcheck(data: bytes) -> dict | None:
    """EPUBCheck (the W3C validator) when Java and the epubcheck package are installed; None otherwise."""
    if shutil.which("java") is None:
        return None
    try:
        import epubcheck  # noqa: F401  (bundles the EPUBCheck jar)
    except ImportError:
        return None
    jar = next(Path(epubcheck.__file__).parent.rglob("epubcheck.jar"), None)
    if jar is None:
        return None
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "book.epub"
        path.write_bytes(data)
        out = subprocess.run(["java", "-jar", str(jar), "--quiet", str(path)], capture_output=True, text=True,  # noqa: S603,S607
                             timeout=180)
    lines = [ln.strip() for ln in (out.stdout + out.stderr).splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.startswith(("ERROR", "FATAL"))]
    warnings = [ln for ln in lines if ln.startswith("WARNING")]
    if out.returncode != 0 and not errors:
        errors.append(f"epubcheck exited {out.returncode}: {' | '.join(lines[-3:])}")
    return {"errors": errors, "warnings": warnings}
