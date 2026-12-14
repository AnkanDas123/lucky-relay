"""Fetch result PDFs ONCE from the source site, shrink them to small WebP
images, and publish them as static files + docs/index.json for the app.
Runs on GitHub Actions (free). Already-stored results are never re-fetched."""
import io, json, os, random, re, shutil, sys, time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, quote

try:
    import pymupdf as fitz  # PyMuPDF (new name)
except ImportError:
    import fitz
import requests
from PIL import Image

SITE = "https://www.lotterysambad.com/"
OUT = "docs"
SLOTS = ["1:00 PM", "6:00 PM", "8:00 PM"]      # index 0,1,2 (same as the app)
SLOT_HOURS = [13, 18, 20]
CHECK_AFTER_MIN = int(os.environ.get("CHECK_AFTER_MIN", "5"))  # start checking at 1:05 / 6:05 / 8:05
KEEP_DAYS = 45                                   # older folders are deleted
TARGET_KB = 120                                  # aim: each page under ~120 KB
LADDER = [(1100, 60), (1000, 50), (900, 45), (800, 40)]  # (width px, quality)
GRAY = os.environ.get("GRAY", "0") == "1"        # 0 = full colour (default)
IST = timezone(timedelta(hours=5, minutes=30))

S = requests.Session()
S.headers.update({
    "User-Agent": "Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36",
    "X-Requested-With": "XMLHttpRequest",
})


def http(url, form=None):
    if form:   # same headers the app sends; without Content-Type the site ignores the form
        r = S.post(url, data=form, timeout=40, headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Referer": SITE})
    else:
        r = S.get(url, timeout=40, headers={"Referer": SITE})
    r.raise_for_status()
    if len(r.content) > 15_000_000:
        raise IOError("too large")
    return r.content


def get_pdf(page, form):
    """Same logic as the app: reply is the PDF, or a page linking to it."""
    url = SITE + page
    b = http(url, form)
    if not b.startswith(b"%PDF"):
        html = b.decode("utf-8", "ignore")
        link = None
        for m in re.finditer(r"""(?i)['"=]\s*([^'"<>\s][^'"<>]*\.pdf)""", html):
            g = m.group(1).strip()
            if "tax/" not in g and "doc/" not in g:
                link = g.replace(" ", "%20")
                break
        if not link:
            print("  reply had no PDF link:", len(b), "bytes:", " ".join(html[:300].split()))
            return None
        b = http(urljoin(url, link))
    return b if b.startswith(b"%PDF") else None


def pdf_to_webp(pdf_bytes):
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    pages = []
    for page in doc:
        data = None
        for width, q in LADDER:
            z = width / page.rect.width
            pix = page.get_pixmap(matrix=fitz.Matrix(z, z),
                                  colorspace=fitz.csGRAY if GRAY else fitz.csRGB,
                                  alpha=False)
            img = Image.frombytes("L" if GRAY else "RGB", (pix.width, pix.height), pix.samples)
            buf = io.BytesIO()
            img.save(buf, "WEBP", quality=q, method=6)
            data = buf.getvalue()
            if len(data) <= TARGET_KB * 1024:
                break
        pages.append(data)
    return pages


def save_pages(folder, pages):
    tmp = folder + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    for i, data in enumerate(pages, 1):
        with open(f"{tmp}/p{i}.webp", "wb") as f:
            f.write(data)
    shutil.rmtree(folder, ignore_errors=True)
    os.replace(tmp, folder)


def try_slot(idx, d, i):
    """Try to fetch one draw. Returns True if newly saved."""
    day_iso, day_site = d.strftime("%Y-%m-%d"), d.strftime("%d-%m-%Y")
    if str(i) in idx["draws"].get(day_iso, {}):
        return False
    slot_time = d.replace(hour=SLOT_HOURS[i], minute=CHECK_AFTER_MIN, second=0, microsecond=0)
    if datetime.now(IST) < slot_time:      # never hit the source before check-start time
        return False
    try:
        form = f"val={day_site}&drawtime={quote(SLOTS[i], safe='').replace('%20', '+')}"
        pdf = get_pdf("lotteryfile.php", form)
        if not pdf:
            print("not published yet:", day_iso, SLOTS[i])
            return False
        pages = pdf_to_webp(pdf)
        save_pages(f"{OUT}/results/{day_iso}/{i}", pages)
        idx["draws"].setdefault(day_iso, {})[str(i)] = {
            "pages": len(pages), "kb": sum(map(len, pages)) // 1024}
        print("saved", day_iso, SLOTS[i], len(pages), "pages")
        return True
    except Exception as e:
        print("failed", day_iso, SLOTS[i], e)
        return False


def nearest_slot(now):
    def gap(i):
        t = now.replace(hour=SLOT_HOURS[i], minute=0, second=0, microsecond=0)
        return abs((now - t).total_seconds())
    return min(range(3), key=gap)


def next_delay(elapsed_min):
    if elapsed_min < 8:
        return 10
    if elapsed_min < 10:
        return 5
    if elapsed_min < 20:
        return random.uniform(2.0, 2.5)
    if elapsed_min
