#!/usr/bin/env python3
"""
woo_email_reader.py: pull the emails out of Dutch Woo-release PDFs.

Works on the scanned "Documenten bij besluit op Woo-verzoek" PDFs published by
Dutch ministries: yellow redaction boxes with the Woo ground printed inside
(5.1.2e, 5.1.2i, "buiten verzoek", ...).

For every input PDF it:
  1. groups pages into documents using the document number in the bottom-right
     corner of each page (e.g. "0011"),
  2. keeps only documents whose first page starts with an email header
     (To/From/Sent/Subject or Van/Aan/Verzonden/Onderwerp),
  3. finds each yellow redaction box, reads the Woo code printed in it,
  4. blanks the boxes, re-OCRs the page in Dutch + English,
  5. puts [REDACTED <code>] markers back where the boxes were.

Output per PDF (next to it, or in --out):
  <name>_emails.txt   readable text, one section per email document
  <name>_emails.csv   (with --csv) one row per message, threads split

Usage:
  python woo_email_reader.py file1.pdf [file2.pdf ...] [--out folder]
                             [--csv] [--pages 39-51,71-76] [--all-pages] [--workers 4]

Requirements: see README.md (Tesseract with Dutch language data, plus
pip install pypdfium2 opencv-python-headless pytesseract numpy pillow).
"""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np
import pypdfium2 as pdfium
import pytesseract
from PIL import Image

DPI = 300
OCR_LANG = 'nld+eng'

HEADER_KEYS = r'(To|From|Sent|Subject|Received|Cc|Van|Aan|Verzonden|Onderwerp|Datum|CC|Ce)'
HEADER_RE = re.compile(rf'^\s*{HEADER_KEYS}\s*:', re.M)

# ---------------------------------------------------------------- PDF access


def page_text(pdf_path, page_no):
    """Text of the PDF's existing OCR layer (1-based page number)."""
    doc = pdfium.PdfDocument(pdf_path)
    try:
        tp = doc[page_no - 1].get_textpage()
        return tp.get_text_range()
    finally:
        doc.close()


def render(pdf_path, page_no, dpi=DPI):
    doc = pdfium.PdfDocument(pdf_path)
    try:
        img = doc[page_no - 1].render(scale=dpi / 72).to_pil().convert('RGB')
        return np.array(img)
    finally:
        doc.close()


def page_count(pdf_path):
    doc = pdfium.PdfDocument(pdf_path)
    n = len(doc)
    doc.close()
    return n

# ---------------------------------------------------- finding email documents


def doc_number(text):
    lines = [l for l in text.splitlines() if l.strip()]
    for l in reversed(lines[-3:]):
        m = re.search(r'\b(\d{4})\s*$', l)
        if m:
            return m.group(1)
    return None


def looks_like_email_start(text):
    head = '\n'.join([l for l in text.splitlines() if l.strip()][:25])
    keys = {m.group(1).lower() for m in HEADER_RE.finditer(head)}
    return len(keys) >= 2


def find_email_documents(pdf_path):
    """Return list of (doc_id, [pages]) for documents that are emails."""
    n = page_count(pdf_path)
    texts = {p: page_text(pdf_path, p) for p in range(1, n + 1)}
    numbered = sum(1 for t in texts.values() if doc_number(t))

    groups = []
    if numbered >= n * 0.5:
        cur = None
        for p in range(1, n + 1):
            num = doc_number(texts[p])
            if num is None or cur is None or num != cur[0]:
                cur = [num or f'p{p}', [p]]
                groups.append(cur)
            else:
                cur[1].append(p)
    else:
        # no document numbers: an email starts on any page with a header block;
        # following pages without a header are treated as continuation pages
        cur = None
        for p in range(1, n + 1):
            if looks_like_email_start(texts[p]):
                cur = [f'p{p}', [p]]
                groups.append(cur)
            elif cur is not None:
                cur[1].append(p)
        return [(d, ps) for d, ps in groups]

    return [(d, ps) for d, ps in groups if looks_like_email_start(texts[ps[0]])]

# --------------------------------------------------------- redaction boxes


def _split_component(comp):
    """Cut a yellow blob into rectangles (boxes on adjacent lines can touch)."""
    rows = []
    for yy in range(comp.shape[0]):
        xs = np.where(comp[yy])[0]
        rows.append((xs.min(), xs.max()) if len(xs) else None)
    bands, start = [], 0
    for yy in range(1, len(rows) + 1):
        if yy == len(rows) or rows[yy] is None or rows[start] is None or \
                abs(rows[yy][0] - rows[start][0]) > 6 or abs(rows[yy][1] - rows[start][1]) > 6:
            if rows[start] is not None:
                bands.append((start, yy))
            start = yy
    out = []
    for a, b in bands:
        if b - a < 10:
            continue
        n, _, st, _ = cv2.connectedComponentsWithStats(comp[a:b].astype(np.uint8))
        for i in range(1, n):
            x, y, w, h, _ = st[i]
            if w >= 15 and h >= 10:
                out.append((x, a + y, x + w, a + y + h))
    return out


def find_boxes(img):
    r, g, b = [img[:, :, i].astype(int) for i in range(3)]
    mask = ((r > 190) & (g > 190) & (b < 150) & (r - b > 80)).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    boxes = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if w < 15 or h < 12 or area < 0.3 * w * h:
            continue
        comp = labels[y:y + h, x:x + w] == i
        for bx0, by0, bx1, by1 in _split_component(comp):
            boxes.append((x + bx0, y + by0, x + bx1, y + by1))
    return boxes


LETTER_E = set('e¢€68&cé')
LETTER_I = set('i1l|!j')
VALID_CODE = re.compile(r'5\.1\.[12][a-i]|5\.1\.5|5\.2')


def snap_code(t):
    """Snap OCR like '9.1.2¢' to a Woo ground (5.1.1a-e, 5.1.2a-i, 5.1.5, 5.2)."""
    t = t.replace(',', '.').replace(' ', '')
    m = re.search(r'(\d)\.?(\d)\.?(\d)?(.?)', t)
    if not m:
        return None
    d2, d3, tail = m.group(2), m.group(3) or '', m.group(4).lower()
    if d2 == '1' and d3 in ('1', '2'):
        if tail in LETTER_E:
            let = 'e'
        elif tail in LETTER_I:
            let = 'i'
        elif tail and tail in 'abcdfgh':
            let = tail
        else:
            let = ''
        return f'5.1.{d3}{let}'
    if d2 == '1' and d3 == '5':
        return '5.1.5'
    if m.group(1) == '5' and d2 == '2' and not d3 and not tail:
        return '5.2'
    return None


def read_code(img, box):
    x0, y0, x1, y1 = box
    crop = img[y0 + 3:y1 - 3, x0 + 3:x1 - 3]
    if crop.size == 0:
        return None
    red = crop[:, :, 0]          # yellow fill + red border are bright here,
    ink = red < 150              # the blue code text is dark
    if ink.sum() < 5:
        return None
    ys, xs = np.where(ink)
    sub = red[max(ys.min() - 4, 0):ys.max() + 4, max(xs.min() - 4, 0):xs.max() + 4]
    fallback = None
    for target in (60, 45, 80, 100, 35):
        for psm in (7, 8):
            f = target / max(sub.shape[0], 1)
            g = cv2.resize(sub, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
            g = cv2.GaussianBlur(g, (3, 3), 0)
            _, g = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            g = cv2.copyMakeBorder(g, 30, 30, 30, 30, cv2.BORDER_CONSTANT, value=255)
            txt = pytesseract.image_to_string(g, config=f'--psm {psm}').strip()
            low = txt.lower()
            if 'buit' in low or 'verzo' in low or 'zoek' in low:
                return 'buiten verzoek'
            code = snap_code(txt)
            if code and VALID_CODE.fullmatch(code):
                return code
            fallback = fallback or code
    return fallback  # e.g. '5.1.2' when the letter can't be read, else None

# -------------------------------------------------------------- page OCR


def group_lines(items):
    items.sort(key=lambda it: (it[1] + it[3]) / 2)
    lines = []
    for it in items:
        cy, hgt = (it[1] + it[3]) / 2, it[3] - it[1]
        for ln in lines:
            if ln['y0'] - 0.15 * hgt <= cy <= ln['y1'] + 0.15 * hgt and \
                    hgt < 3 * (ln['y1'] - ln['y0']) + 5:
                ln['items'].append(it)
                ln['y0'] = min(ln['y0'], it[1])
                ln['y1'] = max(ln['y1'], it[3])
                break
        else:
            lines.append({'y0': it[1], 'y1': it[3], 'items': [it]})
    lines.sort(key=lambda l: l['y0'])
    heights = sorted(l['y1'] - l['y0'] for l in lines) or [30]
    med = heights[len(heights) // 2]
    out, prev_y1 = [], None
    for ln in lines:
        its = sorted(ln['items'], key=lambda it: it[0])
        s = its[0][4]
        for a, b in zip(its, its[1:]):
            if a[4].startswith('[REDACTED') or b[4].startswith('[REDACTED'):
                glue = b[4][0] in '@.,;:)]>' or a[4][-1] in '-([/@<'
            else:
                glue = False  # Tesseract already returns separate words
            s += ('' if glue else ' ') + b[4]
        s = re.sub(r'\s*[|]\s*(?=\[REDACTED)', ' [', s)
        s = re.sub(r'\s*[|]\s*$', '', s)
        if prev_y1 is not None and ln['y0'] - prev_y1 > med * 1.1:
            out.append('')
        out.append(s)
        prev_y1 = ln['y1']
    return '\n'.join(out)


def _init_worker(cmd):
    pytesseract.pytesseract.tesseract_cmd = cmd


def ocr_page(args):
    pdf_path, page_no = args
    img = render(pdf_path, page_no)
    h = img.shape[0]
    boxes = find_boxes(img)
    clean = img.copy()
    for x0, y0, x1, y1 in boxes:
        clean[max(y0 - 6, 0):y1 + 6, max(x0 - 6, 0):x1 + 6] = 255
    data = pytesseract.image_to_data(Image.fromarray(clean), lang=OCR_LANG,
                                     config='--psm 3', output_type=pytesseract.Output.DICT)
    items = []
    for i, t in enumerate(data['text']):
        t = t.strip()
        if t and float(data['conf'][i]) >= 0:   # keep low-confidence words; -1 = layout rows
            x, y = data['left'][i], data['top'][i]
            items.append([x, y, x + data['width'][i], y + data['height'][i], t])
    items += recover_missed_text(clean, items)
    for b in boxes:
        code = read_code(img, b)
        items.append([*b, f'[REDACTED {code}]' if code else '[REDACTED]'])
    # drop only the footer stamps (document id / page number) at the very bottom
    w = img.shape[1]
    items = [it for it in items if not (it[1] > h * 0.9 and re.fullmatch(r'\d{3,8}', it[4])
                                        and (it[0] < w * 0.12 or it[2] > w * 0.88))]
    return page_no, tidy(group_lines(items))


def recover_missed_text(clean, items):
    """Tesseract's layout step sometimes skips a text line (e.g. between rules).
    OCR any band of ink that no recognised word covers."""
    gray = cv2.cvtColor(clean, cv2.COLOR_RGB2GRAY)
    ink = (gray < 160).astype(np.uint8)
    for x0, y0, x1, y1, _ in items:
        ink[max(y0 - 4, 0):y1 + 4, max(x0 - 4, 0):x1 + 4] = 0
    rows = ink.sum(axis=1)
    found, y, h = [], 0, ink.shape[0]
    while y < h:
        if rows[y] > 40:
            y0 = y
            while y < h and rows[y] > 0:
                y += 1
            if 12 <= y - y0 <= 120:
                found.append((max(y0 - 8, 0), min(y + 8, h)))
        y += 1
    extra = []
    for a, b in found:
        band = clean[a:b]
        d = pytesseract.image_to_data(Image.fromarray(band), lang=OCR_LANG, config='--psm 6',
                                      output_type=pytesseract.Output.DICT)
        for i, t in enumerate(d['text']):
            t = t.strip()
            if t and float(d['conf'][i]) >= 60 and re.search(r'[A-Za-z0-9]{2}', t):
                x, yy = d['left'][i], d['top'][i] + a
                box = [x, yy, x + d['width'][i], yy + d['height'][i], t]
                # skip if it overlaps a word we already have
                if not any(min(box[2], o[2]) - max(box[0], o[0]) > 0 and
                           min(box[3], o[3]) - max(box[1], o[1]) > 0 for o in items):
                    extra.append(box)
    return extra


def tidy(text):
    out = []
    for l in text.splitlines():
        s = l.strip()
        nospace = s.replace(' ', '')
        if s and len(s) <= 4 and '[' not in s and len(re.findall(r'[A-Za-z]', s)) < 2:
            continue                                    # stray box-edge fragments
        if len(nospace) > 25 and sum(c in 'ofsaklejiI*' for c in nospace) / len(nospace) > 0.85:
            continue                                    # OCR of ***** separator lines
        out.append(l.rstrip())
    return fix_text('\n'.join(out))


DOMAIN = r'[a-z][a-z0-9-]*(?:\.[a-z0-9-]+)*\.(?:nl|com|eu|org|net|be|de)\b'


# Recurring OCR misreadings seen in these releases (regex, replacement)
KNOWN_FIXES = [
    (r'@nvib\.nl', '@nvlb.nl'),           # NVLB domain, 'l' read as 'i'
    (r'\bGruBen\b', 'Grüßen'),
    (r'\bbencht\b', 'bericht'),
    (r'\bdisclase\b', 'disclose'),
    (r'\bu Is\b', 'u is'),
    (r'e-mai$', 'e-mail'),
    (r'\bverzacht\b', 'verzocht'),
    (r'\bbodenregelgeving\b', 'bodemregelgeving'),
    (r'\bMacht je\b', 'Mocht je'),
    (r'^= (?=Please consider)', ''),
    (r'(?<=\w) (pptx|docx|xlsx)\b', r'.\1'),
]


def fix_line(t):
    t = t.replace('«', '<').replace('»', '>')
    t = re.sub(r'(?<=[a-z])\. (com|nl)\b', r'.\1', t)
    for dom in ('tatasteeleurope', 'tatasteelnederland', 'pelt-hooykaas', 'minienw'):
        pat = r' ?'.join(re.escape(c) for c in dom)          # domain split by stray spaces
        t = re.sub(r'(?<=[@./D])' + pat + r'(?=\.)', dom, t)
    # '@' after a redaction box often comes out as 'D', 'Dd', 'D ' or '@ '
    t = re.sub(r'(\[REDACTED[^\]]*\])[ \t]*(?:Dd|D|@|®|©|\(d|\(D)[ \t]*(?=' + DOMAIN + ')', r'\1@', t)
    t = re.sub(r'@[ \t]+(?=[a-z])', '@', t)
    t = re.sub(r'[®©][ \t]*(?=' + DOMAIN + ')', '@', t)
    t = re.sub(r'(\.(?:nl|com))\}', r'\1]', t)
    t = re.sub(r'\bhtt[op]s?\s?:?\s?//', lambda m: 'https://' if 's' in m.group(0) or 'o' in m.group(0) else 'http://', t)
    t = re.sub(r'(?<=\.nl)j(?=[;,\s]|$)', ']', t)                # '.nlj;' -> '.nl];'
    t = re.sub(r'(?<=\.(?:nl|om))=(?=\s|$)', '>', t)              # '.nl=' -> '.nl>'
    t = re.sub(r'(?<=[A-Za-z])\)\s(?=\[REDACTED[^\]]*\]@)', ' [', t)  # 'DGWB) [x]@' -> 'DGWB [[x]@'
    t = t.replace('{n)', '(n)')
    for wrong, right in KNOWN_FIXES:
        t = re.sub(wrong, right, t)
    t = re.sub(r'^E(?=info@)', 'E ', t)
    t = re.sub(r'(?:(?<=\s)|^)W(?=www\.)', 'W ', t)
    t = re.sub(r'\b([TM])\+(?=\d)', r'\1 +', t)
    t = re.sub(r'\b(Rotterdam|IJmuiden|Productie)(?=[A-Z][a-z]+straat)', r'\1 ', t)
    t = re.sub(r'< (?=\[REDACTED)', '<', t)
    t = re.sub(r'(\[REDACTED[^\]]*\])[ \t]*(?:2|[®©]@?)[ \t]*(?=' + DOMAIN + ')', r'\1@', t)
    t = re.sub(r'[®©]@', '@', t)
    t = re.sub(r'(@[a-z0-9-]+)(?: \.|\. | )(nl|com)\b', r'\1.\2', t)        # '@minienw .nl'
    t = re.sub(r'https:/A?(?=www)', 'https://', t)
    t = re.sub(r'\bwww (?=[a-z][a-z0-9-]+\.(?:nl|com)\b)', 'www.', t)
    # bullets OCR'd as e, ®, ¢, <, o, «
    t = re.sub(r'^\s*(?:e|®|¢|<|«|o|\*)\s+(?=[A-Z0-9])', '• ', t)
    t = re.sub(r'^(Subject|Sent|From|To)\s+(?=(?:RE|FW|Fwd|AW)\b)', r'\1: ', t)
    t = re.sub(r'^Ce:', 'Cc:', t)
    t = re.sub(r'\b(freundlichen) Gr\S{1,4}en\b', r'\1 Grüßen', t)
    t = re.sub(r'\blenW\b', 'IenW', t)
    t = re.sub(r'(?<=[\s:(])O(?=\d)', '0', t)                          # 'O6-' -> '06-'
    t = re.sub(r'\+3110\b', '+31 10', t)
    t = re.sub(r'(?<=[\w)]) (pdf|docx|xlsx|pptx)\b(?=\s|$)',
               lambda m: '.' + m.group(1), t) if re.search(r'\d (pdf|docx|xlsx|pptx)\b|\w (pptx|docx|xlsx)\b', t) else t
    if t.count('(') > t.count(')'):
        t = re.sub(r'(?<=[a-z])\}', ')', t)
    # recipients: 'Name] [x]@dom]' / 'Name [x]@dom]' -> 'Name [[x]@dom]'
    t = re.sub(r'(?<!\d[a-i])(?<!verzoek)(?<!REDACTED)(?<=[A-Za-z])\][ \t]+(?=\[REDACTED[^\]]*\]@)', ' [', t)
    t = re.sub(r'\[mailto:?\s*(?=\[REDACTED)', '[mailto:', t)
    t = re.sub(r'(?<![\[<:])(\[REDACTED[^\]]*\]@[a-z0-9.-]+\.(?:nl|com)\])', r'[\1', t)
    return t


def fix_text(t):
    """Repair recurring OCR slips around redactions, addresses and signatures."""
    lines = []
    for l in t.splitlines():
        letters = re.sub(r'[^A-Za-z]', '', l)
        # decorative bars OCR'd as 'EREEK EERE ...'
        if len(letters) > 10 and sum(c in 'EKRAOS' for c in letters) / len(letters) > 0.85:
            continue
        toks = l.split()
        if len(toks) >= 10 and sum(len(x) <= 3 for x in toks) / len(toks) > 0.8:
            continue                       # separator bars OCR'd as 'SH os ops fs ...'
        lines.append(l)
    t = '\n'.join(fix_line(l) for l in lines)
    t = re.sub(r'[ \t]{2,}', ' ', t)
    return re.sub(r'\n{3,}', '\n\n', t).strip()

# ---------------------------------------------------- split threads for CSV

FIELD_MAP = {
    'from': 'from', 'van': 'from',
    'to': 'to', 'aan': 'to',
    'cc': 'cc', 'ce': 'cc',
    'sent': 'sent', 'verzonden': 'sent', 'datum': 'sent', 'date': 'sent',
    'subject': 'subject', 'onderwerp': 'subject',
    'received': 'received',
}
LINE_KEY = re.compile(r'^\s*(From|To|Cc|CC|Ce|Sent|Subject|Received|Van|Aan|Verzonden|'
                      r'Onderwerp|Datum|Date)\s*:\s*(.*)$', re.I)


def split_messages(text):
    """Split an email document's text into messages with header fields."""
    lines = text.splitlines()
    msgs, cur, in_header = [], None, False
    for line in lines:
        m = LINE_KEY.match(line)
        if m:
            field = FIELD_MAP[m.group(1).lower()]
            if cur is None or not in_header or field in cur['fields']:
                if cur is None or not in_header:
                    cur = {'fields': {}, 'body': []}
                    msgs.append(cur)
                elif field in cur['fields']:
                    cur = {'fields': {}, 'body': []}
                    msgs.append(cur)
            cur['fields'][field] = m.group(2).strip()
            cur['_last'] = field
            in_header = True
        elif cur is not None and in_header and line.strip() and \
                cur.get('_last') in ('to', 'cc') and not re.search(r'[.!?]$', line) \
                and ('@' in line or 'REDACTED' in line):
            cur['fields'][cur['_last']] += ' ' + line.strip()   # wrapped recipient list
        else:
            if cur is None:
                cur = {'fields': {}, 'body': []}
                msgs.append(cur)
            in_header = False
            cur['body'].append(line)
    return [{**m['fields'], 'body': '\n'.join(m['body']).strip()} for m in msgs]

# ------------------------------------------------------------------- main


def parse_pages(spec):
    pages = []
    for part in spec.split(','):
        a, _, b = part.strip().partition('-')
        pages += list(range(int(a), int(b or a) + 1))
    return pages


def download(url, folder='downloads'):
    """Download a PDF from a link (e.g. a Woo publication on open.overheid.nl)."""
    os.makedirs(folder, exist_ok=True)
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (woo-email-reader)'})
    with urllib.request.urlopen(req, timeout=300) as r:
        name = None
        cd = r.headers.get('Content-Disposition') or ''
        m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
        if m:
            name = urllib.parse.unquote(m.group(1))
        if not name:
            name = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(r.geturl()).path)) or 'download'
        name = re.sub(r'[^\w.\- ]', '_', name).strip() or 'download'
        if os.path.splitext(name)[0].lower() in ('file', 'download', 'document', 'pdf', 'content'):
            ids = re.findall(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', url)
            name = f"woo_{ids[0] if ids else hashlib.sha1(url.encode()).hexdigest()[:12]}.pdf"
        if not name.lower().endswith('.pdf'):
            name += '.pdf'
        data = r.read()
    if not data.startswith(b'%PDF'):
        sys.exit(f'The link did not return a PDF: {url}\n'
                 'Use the direct download link of the PDF file (right-click the download button, copy link).')
    path = os.path.join(folder, name)
    with open(path, 'wb') as f:
        f.write(data)
    print(f'downloaded {url} -> {path} ({len(data) / 1e6:.1f} MB)', file=sys.stderr)
    return path


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def load_corrections(corr_dir, pdf_path):
    """Optional hand corrections for one specific PDF: a .json file in corr_dir with
    {"pdf_sha256": "...", "pdf_name": "...", "corrections": [{"find", "replace", "note"}]}.
    Matched on the PDF's fingerprint, so it works whatever the file is called."""
    if not corr_dir or not os.path.isdir(corr_dir):
        return []
    digest, name = sha256(pdf_path), os.path.splitext(os.path.basename(pdf_path))[0]
    for fn in sorted(os.listdir(corr_dir)):
        if not fn.endswith('.json'):
            continue
        with open(os.path.join(corr_dir, fn), encoding='utf-8') as f:
            data = json.load(f)
        if data.get('pdf_sha256') == digest or (not data.get('pdf_sha256') and data.get('pdf_name') == name):
            return data.get('corrections', [])
    return []


def process(pdf_path, out_dir, pages=None, all_pages=False, workers=2,
            write_csv=False, corr_dir=None):
    name = os.path.splitext(os.path.basename(pdf_path))[0]
    if pages:
        docs = [(f'p{p}', [p]) for p in pages]
    elif all_pages:
        docs = [(f'p{p}', [p]) for p in range(1, page_count(pdf_path) + 1)]
    else:
        print(f'[{name}] finding email documents...', file=sys.stderr)
        docs = find_email_documents(pdf_path)
    all_p = [p for _, ps in docs for p in ps]
    print(f'[{name}] {len(docs)} email documents, {len(all_p)} pages to read', file=sys.stderr)
    if not docs:
        print(f'[{name}] no emails found, skipping', file=sys.stderr)
        return

    results = {}
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker,
                             initargs=(pytesseract.pytesseract.tesseract_cmd,)) as ex:
        for i, (p, txt) in enumerate(ex.map(ocr_page, [(pdf_path, p) for p in all_p]), 1):
            results[p] = txt
            print(f'[{name}] page {p} done ({i}/{len(all_p)})', file=sys.stderr)

    doc_text = {d: '\n\n'.join(results[p] for p in ps) for d, ps in docs}
    corrections = load_corrections(corr_dir, pdf_path)
    applied = 0
    for c in corrections:
        for d in doc_text:
            if c['find'] in doc_text[d]:
                doc_text[d] = doc_text[d].replace(c['find'], c['replace'])
                applied += 1
                break
    if corrections:
        print(f'[{name}] applied {applied}/{len(corrections)} hand corrections', file=sys.stderr)

    txt_path = os.path.join(out_dir, f'{name}_emails.txt')
    with open(txt_path, 'w', encoding='utf-8') as f:
        f.write(f'Source: {os.path.basename(pdf_path)}\n'
                'Redactions: [REDACTED <Woo ground>], e.g. 5.1.2e = personal data, '
                "'buiten verzoek' = outside the scope of the request.\n")
        for d, ps in docs:
            rng = str(ps[0]) if len(ps) == 1 else f'{ps[0]}-{ps[-1]}'
            f.write(f"\n{'=' * 70}\nDOCUMENT {d} (PDF page {rng})\n{'=' * 70}\n\n")
            f.write(doc_text[d] + '\n')
    print(f'[{name}] wrote {txt_path}', file=sys.stderr)

    if write_csv:
        csv_path = os.path.join(out_dir, f'{name}_emails.csv')
        with open(csv_path, 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            w.writerow(['source_file', 'document', 'pages', 'message_in_thread',
                        'from', 'to', 'cc', 'sent', 'subject', 'body'])
            for d, ps in docs:
                for k, m in enumerate(split_messages(doc_text[d]), 1):
                    w.writerow([os.path.basename(pdf_path), d, f'{ps[0]}-{ps[-1]}', k,
                                m.get('from', ''), m.get('to', ''), m.get('cc', ''),
                                m.get('sent', ''), m.get('subject', ''), m['body']])
        print(f'[{name}] wrote {csv_path}', file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description='Extract emails from Woo-release PDFs.')
    ap.add_argument('pdfs', nargs='+', help='one or more PDF files or links to PDFs')
    ap.add_argument('--out', help='output folder (default: next to each PDF)')
    ap.add_argument('--pages', help='only these pages, e.g. 39-42,47 (skips auto-detection)')
    ap.add_argument('--all-pages', action='store_true', help='read every page, not just emails')
    ap.add_argument('--skip-done', action='store_true',
                    help='skip PDFs that already have an _emails.txt in the output folder')
    ap.add_argument('--csv', action='store_true', help='also write a spreadsheet, one row per message')
    ap.add_argument('--corrections', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'corrections'),
                    help='folder with optional <pdf name>.json hand corrections')
    ap.add_argument('--workers', type=int, default=max(1, (os.cpu_count() or 2) - 1),
                    help='pages processed in parallel')
    ap.add_argument('--tesseract', help='path to tesseract executable if not on PATH')
    a = ap.parse_args()
    if a.tesseract:
        pytesseract.pytesseract.tesseract_cmd = a.tesseract
    try:
        langs = pytesseract.get_languages()
    except Exception:
        sys.exit('Tesseract not found. Install it (see README) or pass --tesseract PATH.')
    if 'nld' not in langs:
        sys.exit("Tesseract has no Dutch language data ('nld'). See README.")
    for pdf in a.pdfs:
        if re.match(r'https?://', pdf):
            pdf = download(pdf)
        out = a.out or os.path.dirname(os.path.abspath(pdf))
        os.makedirs(out, exist_ok=True)
        name = os.path.splitext(os.path.basename(pdf))[0]
        if a.skip_done and os.path.exists(os.path.join(out, f'{name}_emails.txt')):
            print(f'[{name}] already done, skipping', file=sys.stderr)
            continue
        process(pdf, out, parse_pages(a.pages) if a.pages else None, a.all_pages, a.workers,
                a.csv, a.corrections)


if __name__ == '__main__':
    main()
