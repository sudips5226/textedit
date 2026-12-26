#!/usr/bin/env python3
"""Conversion-quality harness.

    python3 tools/eval.py fetch                 # download eval/corpus.json into eval/corpus
    python3 tools/eval.py run --bin target/release/pdf2word [--modes flow,exact] [--only NAME]
    python3 tools/eval.py compare eval/report/results.json eval/baseline.json
    python3 tools/eval.py edits --bin target/release/pdf2word    # edit trials
    python3 tools/eval.py compare-edits eval/report/edits.json eval/edit-baseline.json
    python3 tools/eval.py scans --bin target/release/pdf2word    # scan quality
    python3 tools/eval.py compare-scans eval/report/scans.json eval/scan-baseline.json

For every document the PDF is converted, the DOCX is rendered back to PDF with
LibreOffice, and both are compared:

* visual  – symmetric ink agreement of the rendered pages (blurred masks, 0..1)
* text_f1 – bag-of-words F1 between the PDF text and the text of the rendered DOCX
* order   – similarity of the word sequences (reading order)
* pages   – page-count agreement (min/max)
* lines   – share of PDF lines whose break is reproduced (flow mode only)

Requires: LibreOffice (with its Math component), poppler-utils, Pillow.
LibreOffice stands in for Word as the renderer, so absolute numbers include
its own differences (kerning, font substitution); use them to compare
versions of the converter, not as an absolute truth.
"""
import argparse
import difflib
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "eval"
FIXTURES = ROOT / "crates" / "core" / "tests" / "fixtures"


def load_corpus():
    docs = json.loads((EVAL / "corpus.json").read_text())
    # The repository's own fixtures are part of the corpus as well.
    for p in sorted(FIXTURES.glob("*.pdf")):
        docs.append({"name": "fixture-" + p.stem, "path": str(p), "pages": None, "notes": "test fixture"})
    return docs


def doc_path(d):
    return Path(d["path"]) if "path" in d else EVAL / "corpus" / (d["name"] + ".pdf")


def cmd_fetch(args):
    (EVAL / "corpus").mkdir(parents=True, exist_ok=True)
    manifest = json.loads((EVAL / "corpus.json").read_text())
    changed = False
    for d in manifest:
        dest = doc_path(d)
        if not dest.exists():
            print("downloading", d["name"])
            with urllib.request.urlopen(d["url"], timeout=120) as r:
                dest.write_bytes(r.read())
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if "sha256" not in d:
            d["sha256"] = digest
            changed = True
        elif d["sha256"] != digest:
            sys.exit(f"{d['name']}: checksum mismatch ({digest})")
    if changed:
        (EVAL / "corpus.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")
    print(f"{len(manifest)} documents ready in {EVAL / 'corpus'}")


# ---------------------------------------------------------------- metrics


def words(text):
    """The words of a text, lower case. A word keeps its combining marks
    (Arabic vowel signs, Hebrew points). Right-to-left words count the same
    whichever way round a tool returns them: pdftotext gives the letters of
    Arabic and Hebrew in the order they stand on the page (reversed), Word
    files hold them in reading order."""
    text = unicodedata.normalize("NFKC", text).replace("\u00ad", "").lower()
    out, cur = [], []
    for c in text + " ":
        if c.isalnum() or c == "_" or (cur and unicodedata.category(c).startswith("M")):
            cur.append(c)
        elif cur:
            w = "".join(cur)
            cur = []
            if any(unicodedata.bidirectional(ch) in ("R", "AL") for ch in w):
                w = min(w, w[::-1])
            out.append(w)
    return out


def pdf_text(pdf, pages=None, layout=False):
    cmd = ["pdftotext", "-q", "-cropbox"] + (["-layout"] if layout else [])
    if pages:
        a, _, b = pages.partition("-")
        cmd += ["-f", a, "-l", b or a]
    out = subprocess.run(cmd + [str(pdf), "-"], capture_output=True, text=True, errors="replace")
    return out.stdout


def page_numbers(spec):
    """'2-22,25' as a set of page numbers."""
    out = set()
    for part in filter(None, (p.strip() for p in (spec or "").split(","))):
        a, _, b = part.partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return out


def ocr_page(d, pdf, n):
    """Page `n` read by Tesseract from a 300 dpi rendering, for pages whose own
    text is unreadable (kept in eval/corpus/reference, by the file's checksum)."""
    cache = EVAL / "corpus" / "reference" / f"{d['name']}-{d.get('sha256', 'local')[:12]}-p{n}.txt"
    if cache.exists():
        return cache.read_text()
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["pdftoppm", "-q", "-gray", "-r", "300", "-png", "-f", str(n), "-l", str(n), str(pdf), f"{tmp}/p"],
                       capture_output=True, check=True)
        img = next(Path(tmp).glob("p-*.png"))
        text = subprocess.run(["tesseract", str(img), "-", "-l", "eng"], capture_output=True, text=True,
                              errors="replace", check=True).stdout
    cache.write_text(text)
    return text


def reference_text(d, pdf, pages=None, layout=False):
    """What a reader sees on the original pages: the PDF's own text, except on
    the pages listed in the corpus entry's `ocr_pages`, whose text layer is
    broken (wrong character codes), where the page is read with OCR."""
    ocr = page_numbers(d.get("ocr_pages"))
    if not ocr:
        return pdf_text(pdf, pages, layout)
    if pages:
        a, _, b = pages.partition("-")
        numbers = range(int(a), int(b or a) + 1)
    else:
        numbers = range(1, page_count(pdf) + 1)
    return "\f".join(ocr_page(d, pdf, n) if n in ocr else pdf_text(pdf, str(n), layout) for n in numbers)


def docx_text(path):
    parts = []
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if re.match(r"word/(document|footnotes)\.xml$", n)]
        for n in sorted(names, key=lambda n: (n != "word/document.xml", n)):
            xml = z.read(n).decode("utf-8", "replace")
            xml = re.sub(r"</w:p>", "\n", xml)
            xml = re.sub(r"<w:tab/>", " ", xml)
            parts += re.findall(r"<(?:w|m):t(?: [^>]*)?>([^<]*)</(?:w|m):t>", xml)
            parts.append("\n")
    return html.unescape(" ".join(parts))


def text_scores(orig, conv):
    a, b = words(orig), words(conv)
    if not a and not b:
        return 1.0, 1.0
    ca, cb = Counter(a), Counter(b)
    common = sum((ca & cb).values())
    p = common / max(1, sum(cb.values()))
    r = common / max(1, sum(ca.values()))
    f1 = 0.0 if p + r == 0 else 2 * p * r / (p + r)
    order = difflib.SequenceMatcher(None, a[:3000], b[:3000], autojunk=False).ratio()
    return round(f1, 4), round(order, 4)


def render(pdf, outdir, prefix, pages=None, dpi=36, limit=10):
    # The crop box is the page a viewer shows (pdftoppm renders the media box
    # unless told otherwise), as for the text, read with -cropbox.
    cmd = ["pdftoppm", "-q", "-cropbox", "-gray", "-r", str(dpi), "-png"]
    first = 1
    if pages:
        a, _, b = pages.partition("-")
        first = int(a)
        cmd += ["-f", a, "-l", b or a]
    else:
        cmd += ["-l", str(limit)]
    subprocess.run(cmd + [str(pdf), str(outdir / prefix)], capture_output=True)
    return sorted(outdir.glob(prefix + "-*.png"))[:limit]


def visual_score(orig_imgs, conv_imgs):
    from PIL import Image, ImageChops, ImageFilter

    scores = []
    for i, o in enumerate(orig_imgs):
        if i >= len(conv_imgs):
            scores.append(0.0)
            continue
        a = Image.open(o).convert("L")
        b = Image.open(conv_imgs[i]).convert("L").resize(a.size)
        ma = a.point(lambda v: 255 if v < 170 else 0)
        mb = b.point(lambda v: 255 if v < 170 else 0)
        da, db = ma.filter(ImageFilter.MaxFilter(5)), mb.filter(ImageFilter.MaxFilter(5))
        ink_a, ink_b = sum(1 for v in ma.getdata() if v), sum(1 for v in mb.getdata() if v)
        if ink_a + ink_b == 0:
            scores.append(1.0)
            continue
        hit_a = sum(1 for v in ImageChops.multiply(ma, db).getdata() if v)
        hit_b = sum(1 for v in ImageChops.multiply(mb, da).getdata() if v)
        scores.append((hit_a + hit_b) / (ink_a + ink_b))
    return round(sum(scores) / len(scores), 4) if scores else 0.0


def line_breaks(orig_layout, conv_pdf):
    """Share of the original's lines (`orig_layout`: its text laid out) whose
    break the rendered DOCX reproduces."""
    def lines(text):
        return [w for w in (words(l) for l in text.splitlines()) if len(w) >= 3]

    a, b = lines(orig_layout), lines(pdf_text(conv_pdf, layout=True))
    ends = Counter((l[-1], len(l)) for l in b)
    hit = 0
    for l in a:
        k = (l[-1], len(l))
        if ends[k] > 0:
            ends[k] -= 1
            hit += 1
    return round(hit / len(a), 4) if a else 1.0


def page_count(pdf, pages=None):
    if pages:
        a, _, b = pages.partition("-")
        return int(b or a) - int(a) + 1
    out = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, errors="replace").stdout
    m = re.search(r"Pages:\s+(\d+)", out)
    return int(m.group(1)) if m else 0


def docx_digest(path):
    """A fingerprint of a DOCX's contents (its parts, not the zip's own bytes):
    the same conversion gives the same fingerprint on every machine."""
    h = hashlib.sha256()
    with zipfile.ZipFile(path) as z:
        for n in sorted(z.namelist()):
            h.update(n.encode() + b"\0" + z.read(n) + b"\0")
    return h.hexdigest()[:16]


def renderer_version():
    out = subprocess.run(["soffice", "--version"], capture_output=True, text=True, errors="replace").stdout.strip()
    m = re.match(r"(LibreOffice \S+)", out)
    return m.group(1) if m else (out or "unknown")


# ---------------------------------------------------------------- run


def cmd_run(args):
    out = Path(args.out).resolve()
    if out.exists():
        shutil.rmtree(out)
    (out / "img").mkdir(parents=True)
    work = Path(tempfile.mkdtemp(prefix="pdf2word-eval-"))
    modes = args.modes.split(",")
    docs = [d for d in load_corpus() if not args.only or args.only in d["name"]]
    docs_by_name = {d["name"]: d for d in docs}
    # The fonts the converter sees are fixed (see TRIAL_FONT_DIRS), so a
    # conversion gives the same DOCX on every machine and a change in it is
    # a change in the converter.
    env = trial_env()
    renderer = renderer_version()
    results = []
    for d in docs:
        src = doc_path(d)
        if not src.exists():
            print("missing", src, "- run `fetch` first")
            continue
        for mode in modes:
            name = f"{d['name']}.{mode}"
            docx = work / f"{name}.docx"
            cmd = [args.bin, "-q", "-m", mode, str(src), "-o", str(docx)] + (args.args.split() if args.args else [])
            if d.get("pages"):
                cmd += ["-p", d["pages"]]
            t0 = time.time()
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=env)
                ok = proc.returncode == 0 and docx.exists()
                err = proc.stderr.strip().splitlines()[-1:] if not ok else []
            except subprocess.TimeoutExpired:
                ok, err = False, ["timeout"]
            results.append({"name": d["name"], "mode": mode, "notes": d.get("notes", ""), "ok": ok,
                            "error": err[0] if err else "", "seconds": round(time.time() - t0, 2),
                            "_docx": str(docx), "_src": str(src), "_pages": d.get("pages")})
    # Render all DOCX files with one LibreOffice call per batch (much faster).
    docxs = [r["_docx"] for r in results if r["ok"]]
    for i in range(0, len(docxs), 20):
        # A private LibreOffice profile: does not clash with a running LibreOffice.
        subprocess.run(["soffice", f"-env:UserInstallation=file://{work}/lo-profile", "--headless",
                        "--convert-to", "pdf", "--outdir", str(work)] + docxs[i:i + 20],
                       capture_output=True, timeout=1800)
    for r in results:
        if not r["ok"]:
            continue
        conv_pdf = Path(r["_docx"]).with_suffix(".pdf")
        if not conv_pdf.exists():
            r.update(ok=False, error="LibreOffice could not render the DOCX")
            continue
        src, pages = Path(r["_src"]), r["_pages"]
        tag = f"{r['name']}.{r['mode']}"
        oi = render(src, out / "img", tag + ".orig", pages)
        ci = render(conv_pdf, out / "img", tag + ".conv")
        # Words a reader sees (headers and footers on every page, page-number fields
        # resolved) from the rendering; reading order from the document's logical text.
        doc = docs_by_name[r["name"]]
        orig_text = reference_text(doc, src, pages)
        f1, _ = text_scores(orig_text, pdf_text(conv_pdf))
        _, order = text_scores(orig_text, docx_text(r["_docx"]))
        po, pc = page_count(src, pages), page_count(conv_pdf)
        r.update(
            digest=docx_digest(r["_docx"]),
            renderer=renderer,
            visual=visual_score(oi, ci),
            text_f1=f1,
            order=order,
            pages=round(min(po, pc) / max(po, pc), 4) if max(po, pc) else 1.0,
            pages_orig=po,
            pages_conv=pc,
            lines=line_breaks(reference_text(doc, src, pages, layout=True), conv_pdf) if r["mode"] == "flow" else None,
            thumbs=[p.name for p in (oi[:2] + ci[:2])],
        )
        r["score"] = round(0.4 * r["visual"] + 0.4 * r["text_f1"] + 0.2 * r["pages"], 4)
    for r in results:
        for k in ("_docx", "_src", "_pages"):
            r.pop(k, None)
    (out / "results.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))
    write_reports(results, out)
    shutil.rmtree(work, ignore_errors=True)
    bad = [r for r in results if not r["ok"]]
    print(f"{len(results)} conversions, {len(bad)} failed; report in {out}")
    for r in bad:
        print("  FAILED", r["name"], r["mode"], r["error"])


def write_reports(results, out):
    def avg(key, mode):
        v = [r[key] for r in results if r["mode"] == mode and r.get(key) is not None]
        return sum(v) / len(v) if v else 0.0

    modes = sorted({r["mode"] for r in results})
    md = ["# Conversion quality", "", "| mode | score | visual | text F1 | order | pages | lines |", "|---|---|---|---|---|---|---|"]
    for m in modes:
        md.append(f"| {m} | {avg('score', m):.3f} | {avg('visual', m):.3f} | {avg('text_f1', m):.3f} | {avg('order', m):.3f} | {avg('pages', m):.3f} | {avg('lines', m):.3f} |")
    md += ["", "| document | mode | score | visual | text F1 | order | pages | lines | s |", "|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        if not r["ok"]:
            md.append(f"| {r['name']} | {r['mode']} | **failed** | {r['error']} | | | | | |")
            continue
        lines = "" if r["lines"] is None else f"{r['lines']:.2f}"
        md.append(f"| {r['name']} | {r['mode']} | {r['score']:.3f} | {r['visual']:.3f} | {r['text_f1']:.3f} | {r['order']:.3f} | "
                  f"{r['pages_conv']}/{r['pages_orig']} | {lines} | {r['seconds']} |")
    (out / "report.md").write_text("\n".join(md) + "\n")
    rows = []
    for r in results:
        if not r["ok"]:
            rows.append(f"<tr><td>{html.escape(r['name'])}</td><td>{r['mode']}</td><td colspan=3 class=bad>failed: {html.escape(r['error'])}</td></tr>")
            continue
        imgs = "".join(f"<img src='img/{t}' loading=lazy>" for t in r["thumbs"])
        rows.append(f"<tr><td>{html.escape(r['name'])}<br><small>{html.escape(r['notes'])}</small></td><td>{r['mode']}</td>"
                    f"<td>{r['score']:.3f}<br><small>visual {r['visual']:.2f} · text {r['text_f1']:.2f} · order {r['order']:.2f} · pages {r['pages_conv']}/{r['pages_orig']}</small></td><td>{imgs}</td></tr>")
    (out / "report.html").write_text(
        "<!doctype html><meta charset=utf-8><title>Conversion quality</title><style>body{font:14px sans-serif;margin:16px}"
        "td{border-top:1px solid #ccc;padding:6px;vertical-align:top}img{height:220px;margin:2px;border:1px solid #999}"
        ".bad{color:#b00}</style><h1>Conversion quality</h1><p>Thumbnails: original pages, then the converted DOCX rendered by LibreOffice.</p>"
        "<table>" + "".join(rows) + "</table>")


def cmd_compare(args):
    """Score drops beyond the tolerance fail, unless the DOCX is the same as
    the baseline's (same fingerprint): then only the renderer changed
    (another LibreOffice version or its fonts), and the drop is reported
    without failing."""
    cur = {(r["name"], r["mode"]): r for r in json.loads(Path(args.results).read_text())}
    base = {(r["name"], r["mode"]): r for r in json.loads(Path(args.baseline).read_text())}
    problems, drift, same = [], [], 0
    for k, b in base.items():
        c = cur.get(k)
        if c is None:
            continue
        unchanged = bool(b.get("digest")) and b.get("digest") == c.get("digest")
        same += unchanged
        if b.get("ok") and not c.get("ok"):
            problems.append(f"{k}: now fails ({c.get('error')})")
        elif b.get("ok") and c.get("score", 0) < b.get("score", 0) - args.tolerance:
            (drift if unchanged else problems).append(f"{k}: score {b['score']:.3f} → {c['score']:.3f}")
    better = [k for k, c in cur.items() if k in base and c.get("score", 0) > base[k].get("score", 0) + args.tolerance]
    renderers = lambda rs: sorted({r.get("renderer", "unknown") for r in rs.values() if r.get("ok")})
    print(f"baseline rendered with {', '.join(renderers(base))}; this run with {', '.join(renderers(cur))}")
    print(f"{same} of {len(base)} DOCX files are the same as the baseline's")
    print(f"{len(better)} improved, {len(problems)} regressed, {len(drift)} dropped with the same DOCX (tolerance {args.tolerance})")
    for p in drift:
        print("  RENDERER", p)
    for p in problems:
        print("  REGRESSION", p)
    sys.exit(1 if problems else 0)


# The edit trials redraw text with installed fonts where a PDF's own lack
# letters, so their results depend on the fonts a machine has. They only see
# these folders: the Ubuntu 24.04 packages fonts-dejavu-core,
# fonts-liberation, fonts-crosextra-carlito, fonts-crosextra-caladea,
# fonts-freefont-ttf and fonts-ipafont-gothic, which CI installs (set
# PDF2WORD_FONT_DIRS to override).
TRIAL_FONT_DIRS = ["/usr/share/fonts/truetype/" + d for d in ("dejavu", "liberation", "crosextra", "freefont")] + [
    "/usr/share/fonts/opentype/ipafont-gothic"]


def trial_env():
    env = dict(os.environ)
    env.setdefault("PDF2WORD_FONT_DIRS", os.pathsep.join(TRIAL_FONT_DIRS))
    missing = [d for d in env["PDF2WORD_FONT_DIRS"].split(os.pathsep) if d and not Path(d).is_dir()]
    if missing:
        print("warning: font folders missing, results will differ from the baseline: " + ", ".join(missing))
    return env


def cmd_edits(args):
    """Edit quality: `pdf2word --edit-trials` on every document (a fixed set of
    edits, each on a copy), with its score (100 = nothing outside the edit
    changed) and whether the page reads as the edit meant."""
    out = Path(args.out)
    work = out / "edits"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    env = trial_env()
    results = []
    for d in load_corpus():
        if args.only and args.only not in d["name"]:
            continue
        pdf = doc_path(d)
        if not pdf.exists():
            print(f"{d['name']}: missing (run fetch)")
            continue
        t0 = time.time()
        p = subprocess.run([args.bin, "--edit-trials", "-q", "-o", str(work), str(pdf)], capture_output=True, text=True, timeout=600, env=env)
        lines = [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]
        if p.returncode != 0 and not lines:
            lines = [{"error": (p.stderr.strip().splitlines() or ["failed"])[-1]}]
        for r in lines:
            r["name"] = d["name"]
            r.pop("file", None)
            results.append(r)
        trials = [r for r in lines if "edit" in r]
        passed = sum(r["passed"] for r in trials)
        note = lines[0].get("skipped") or lines[0].get("error") if lines and not trials else ""
        print(f"{d['name']:32} {passed}/{len(trials)} passed  {time.time() - t0:5.1f}s  {note or ''}")
    (out / "edits.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))
    trials = [r for r in results if "edit" in r]
    by_edit = {}
    for r in trials:
        by_edit.setdefault(r["edit"], []).append(r)
    md = ["# Edit trials", "", f"{sum(r['passed'] for r in trials)} of {len(trials)} edits passed "
          f"on {len({r['name'] for r in trials})} documents.", "",
          "| Edit | Passed | Mean score |", "|---|---|---|"]
    for e, rs in by_edit.items():
        md.append(f"| {e} | {sum(r['passed'] for r in rs)}/{len(rs)} | {sum(r['score'] for r in rs) / len(rs):.1f} |")
    md += ["", "## Fell short", ""]
    for r in trials:
        if not r["passed"]:
            why = r["error"] or "; ".join(r["notes"]) or ("does not read as meant" if not r["text_ok"] else "")
            md.append(f"* **{r['name']}** {r['edit']} (score {r['score']}): {html.escape(why[:300])}")
    (out / "edits.md").write_text("\n".join(md) + "\n")
    print(f"{sum(r['passed'] for r in trials)}/{len(trials)} edit trials passed; report in {out / 'edits.md'}")


def cmd_compare_edits(args):
    key = lambda r: (r["name"], r.get("edit"))
    cur = {key(r): r for r in json.loads(Path(args.results).read_text()) if "edit" in r}
    base = {key(r): r for r in json.loads(Path(args.baseline).read_text()) if "edit" in r}
    problems = []
    for k, b in base.items():
        c = cur.get(k)
        if c is None:
            problems.append(f"{k}: no longer tried")
        elif b["passed"] and not c["passed"]:
            problems.append(f"{k}: now falls short ({c['error'] or '; '.join(c['notes']) or 'does not read as meant'})")
        elif c["score"] < b["score"] - args.tolerance:
            problems.append(f"{k}: score {b['score']} → {c['score']}")
    better = [k for k, c in cur.items() if k in base and c["passed"] and not base[k]["passed"]]
    print(f"{len(better)} now pass, {len(problems)} regressed")
    for k in better:
        print("  FIXED", k)
    for p in problems:
        print("  REGRESSION", p)
    sys.exit(1 if problems else 0)

# Scan quality: scan-like copies of fixtures whose text is known (rendered,
# turned a little, blurred, with paper noise, saved as JPEG or 1-bit), then
# made searchable (how much of the text OCR reads, and how little it
# invents) and edited in the picture (one word replaced: how much else
# changed, and whether the page then reads as meant).
SCAN_CASES = [
    # name, source, page, rotation (degrees), 1-bit
    ("report", "report.pdf", 1, 0.5, False),
    ("report-bw", "report.pdf", 1, -0.3, True),
    ("twocol", "twocol.pdf", 1, -0.6, False),
    ("invoice", "invoice.pdf", 1, 0.4, False),
    ("typography", "typography.pdf", 1, 0.0, False),
    ("tables", "tables.pdf", 1, 0.3, False),
    # Already a scan: a letter with a signature, a pencil note and a stamp
    # (none of which may become text).
    ("signed", "signed.pdf", 1, None, False),
]


def make_scan(src, page, rotation, bilevel, out, workdir, seed):
    """A scan-like PDF of one page of `src` (200 dpi), the same every time."""
    from PIL import Image, ImageFilter
    prefix = workdir / f"page-{seed}"
    subprocess.run(["pdftoppm", "-r", "200", "-f", str(page), "-l", str(page), "-singlefile", "-png", str(src), str(prefix)], check=True)
    img = Image.open(f"{prefix}.png").convert("RGB")
    img = img.rotate(rotation, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
    img = img.filter(ImageFilter.GaussianBlur(0.6))
    # Paper grain from a seeded tile, so every run scans alike.
    import random
    rnd = random.Random(seed)
    tile = Image.new("L", (64, 64))
    tile.putdata([max(0, min(255, int(rnd.gauss(128, 10)))) for _ in range(64 * 64)])
    grain = Image.new("L", img.size)
    for y in range(0, img.height, 64):
        for x in range(0, img.width, 64):
            grain.paste(tile, (x, y))
    shade = Image.merge("RGB", (grain, grain, grain))
    img = Image.blend(img, shade, 0.06)
    img = img.point(lambda v: min(255, int(v * 1.06)))
    if bilevel:
        img.convert("L").point(lambda v: 255 if v > 150 else 0).convert("1").save(out, "PDF", resolution=200.0)
    else:
        img.save(out, "PDF", resolution=200.0, quality=72)


def cmd_scans(args):
    out = Path(args.out)
    work = out / "scans"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    env = trial_env()
    results = []
    for seed, (name, source, page, rotation, bilevel) in enumerate(SCAN_CASES):
        if args.only and args.only not in name:
            continue
        t0 = time.time()
        src = FIXTURES / source
        truth_file = EVAL / "scan-truth" / f"{name}.txt"
        truth = truth_file.read_text() if truth_file.exists() else pdf_text(src, str(page))
        if rotation is None:
            scan = src
        else:
            scan = work / f"{name}.pdf"
            make_scan(src, page, rotation, bilevel, scan, work, seed)
        r = {"name": name}
        # What OCR reads, through the searchable layer.
        searchable = work / f"{name}-searchable.pdf"
        p = subprocess.run([args.bin, "-q", "--searchable", "--lang", "eng", "-o", str(searchable), str(scan)], capture_output=True, text=True, timeout=600, env=env)
        if p.returncode != 0:
            r["error"] = (p.stderr.strip().splitlines() or ["--searchable failed"])[-1]
            results.append(r)
            print(f"{name:12} error: {r['error']}")
            continue
        read = pdf_text(searchable)
        tw, rw = Counter(words(truth)), Counter(words(read))
        common = sum((tw & rw).values())
        r["recall"] = round(common / max(1, sum(tw.values())), 4)
        r["precision"] = round(common / max(1, sum(rw.values())), 4)
        r["invented"] = sorted((rw - tw).keys())[:20]
        # One word replaced in the picture: a word read right, once, of a
        # middling length (a longer replacement, so the words after it move).
        once = [w for w in tw if tw[w] == 1 and rw[w] == 1 and w.isalpha() and 5 <= len(w) <= 12]
        once.sort(key=lambda w: (abs(len(w) - 8), w))
        if once:
            old = next((m.group(0) for m in re.finditer(r"\w+", truth) if m.group(0).lower() == once[0]), once[0])
            new = old + "ed" if not old.endswith("ed") else old[:-2] + "ing"
            edited = work / f"{name}-edited.pdf"
            p = subprocess.run([args.bin, "--replace", f"{old}={new}", "--whole-word", "--match-case", "--check", "--lang", "eng", "-o", str(edited), str(scan)],
                               capture_output=True, text=True, timeout=600, env=env)
            m = re.search(r"edit quality ([\d.]+)/100", p.stdout + p.stderr)
            r["edit"] = f"{old} → {new}"
            r["edit_score"] = float(m.group(1)) if m else 0.0
            after = Counter(words(pdf_text(edited))) if edited.exists() else Counter()
            r["edit_reads"] = after[new.lower()] >= 1 and after[old.lower()] == 0
            if p.returncode != 0:
                r["edit_error"] = (p.stderr.strip().splitlines() or ["--replace failed"])[-1]
        results.append(r)
        print(f"{name:12} recall {r['recall']:.3f}  precision {r['precision']:.3f}  edit {r.get('edit_score', '-')}"
              f"{'' if r.get('edit_reads', True) else ' (does not read as meant)'}  {time.time() - t0:5.1f}s")
    (out / "scans.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))
    md = ["# Scan quality", "", "| Scan | Words read | Words right | Edit | Score | Reads |", "|---|---|---|---|---|---|"]
    for r in results:
        md.append(f"| {r['name']} | {r.get('recall', '-')} | {r.get('precision', '-')} | {html.escape(r.get('edit', '-'))} | {r.get('edit_score', '-')} | {r.get('edit_reads', '-')} |")
    md += ["", "Words read: share of the page's words OCR found. Words right: share of the words OCR gave that are on the page."]
    for r in results:
        if r.get("invented"):
            md.append(f"* **{r['name']}** invented: {html.escape(', '.join(r['invented']))}")
    (out / "scans.md").write_text("\n".join(md) + "\n")


def cmd_compare_scans(args):
    cur = {r["name"]: r for r in json.loads(Path(args.results).read_text())}
    base = {r["name"]: r for r in json.loads(Path(args.baseline).read_text())}
    problems, better = [], []
    for k, b in base.items():
        c = cur.get(k)
        if c is None or "error" in c:
            problems.append(f"{k}: {'not tried' if c is None else c['error']}")
            continue
        for key in ("recall", "precision"):
            if c.get(key, 0) < b.get(key, 0) - args.tolerance:
                problems.append(f"{k}: {key} {b[key]} → {c[key]}")
            elif c.get(key, 0) > b.get(key, 0) + args.tolerance:
                better.append(f"{k}: {key} {b[key]} → {c[key]}")
        if "edit_score" in b:
            if c.get("edit_score", 0) < b["edit_score"] - 0.5:
                problems.append(f"{k}: edit score {b['edit_score']} → {c.get('edit_score')}")
            if b.get("edit_reads") and not c.get("edit_reads"):
                problems.append(f"{k}: the edit ({c.get('edit')}) no longer reads as meant")
    print(f"{len(better)} better, {len(problems)} regressed")
    for x in better:
        print("  BETTER", x)
    for x in problems:
        print("  REGRESSION", x)
    sys.exit(1 if problems else 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fetch")
    r = sub.add_parser("run")
    r.add_argument("--bin", default=str(ROOT / "target" / "release" / "pdf2word"))
    r.add_argument("--modes", default="flow,exact")
    r.add_argument("--only")
    r.add_argument("--args", help="extra converter arguments, e.g. \"--no-lists\"")
    r.add_argument("--out", default=str(EVAL / "report"))
    c = sub.add_parser("compare")
    c.add_argument("results")
    c.add_argument("baseline")
    c.add_argument("--tolerance", type=float, default=0.03)
    e = sub.add_parser("edits")
    e.add_argument("--bin", default=str(ROOT / "target" / "release" / "pdf2word"))
    e.add_argument("--only")
    e.add_argument("--out", default=str(EVAL / "report"))
    ce = sub.add_parser("compare-edits")
    ce.add_argument("results")
    ce.add_argument("baseline")
    ce.add_argument("--tolerance", type=float, default=0.5)
    sc = sub.add_parser("scans")
    sc.add_argument("--bin", default=str(ROOT / "target" / "release" / "pdf2word"))
    sc.add_argument("--only")
    sc.add_argument("--out", default=str(EVAL / "report"))
    cs = sub.add_parser("compare-scans")
    cs.add_argument("results")
    cs.add_argument("baseline")
    cs.add_argument("--tolerance", type=float, default=0.01)
    args = ap.parse_args()
    {"fetch": cmd_fetch, "run": cmd_run, "compare": cmd_compare, "edits": cmd_edits, "compare-edits": cmd_compare_edits,
     "scans": cmd_scans, "compare-scans": cmd_compare_scans}[args.cmd](args)


if __name__ == "__main__":
    main()
