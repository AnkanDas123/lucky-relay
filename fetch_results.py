"""Fetch result PDFs ONCE from the source site, shrink them to small WebP
images, and publish them as static files + docs/index.json for the app.
Runs on GitHub Actions (free). Already-stored results are never re-fetched."""
import bisect, io, json, os, random, re, shutil, sys, time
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
                name = ["MN", "DN", "EN"][i] + d.strftime("%d%m%y") + ".PDF"
        pdf = (get_pdf("getfileresults.php", "filename=" + name)
               or get_pdf("lotteryfile.php", form))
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
    # minutes since draw: 5-8 -> 10 s | 8-10 -> 5 s | 10-20 -> 2-2.5 s | 20-40 -> 10 s | 40+ -> 30 s
    k = bisect.bisect_right([8, 10, 20, 40], elapsed_min)
    return [10, 5, random.uniform(2.0, 2.5), 10, 30][k]


def main():
    os.makedirs(OUT, exist_ok=True)
    idx_path = f"{OUT}/index.json"
    try:
        idx = json.load(open(idx_path))
    except Exception:
        idx = {}
    if not isinstance(idx, dict):
        idx = {}
    idx.setdefault("draws", {})
    idx.setdefault("bumper", {})
    changed = False
    now = datetime.now(IST)
    wait = int(os.environ.get("WAIT_MINUTES", "0"))   # >0: poll until found

    if wait:
        # Started before a draw. No requests until draw time + 5 min, then:
        #   +5 to +8 min  -> every 10 s
        #   +8 to +10 min -> every 5 s
        #   +10 to +20    -> every 2.0-2.5 s
        # (then it backs off: +20 to +40 every 10 s, later every 30 s,
        #  so a late result doesn't hammer the source)
        check_after = float(os.environ.get("CHECK_AFTER_MIN", "5"))
        i = nearest_slot(now)
        day_iso = now.strftime("%Y-%m-%d")
        slot_time = now.replace(hour=SLOT_HOURS[i], minute=0, second=0, microsecond=0)
        deadline = slot_time + timedelta(minutes=int(os.environ.get("WAIT_AFTER_MIN", "60")))
        while datetime.now(IST) < deadline:
            if str(i) in idx["draws"].get(day_iso, {}):
                break                              # already stored earlier
            elapsed = (datetime.now(IST) - slot_time).total_seconds() / 60
            if elapsed < check_after:              # too early: wait, no requests
                time.sleep(min(20, (check_after - elapsed) * 60))
                continue
            if try_slot(idx, datetime.now(IST), i):
                changed = True
                break
            time.sleep(next_delay(elapsed))
    else:
        for back in (0, 1):                        # manual / catch-up run
            d = now - timedelta(days=back)
            for i in range(3):
                changed |= try_slot(idx, d, i)

    # Bumper / monthly PDFs: only new ones, max 3 per run
    if changed or not wait:
        try:
            html = http(SITE + "old-result.php").decode("utf-8", "ignore")
            opts = re.findall(r'(?i)<option\s+value="([^"]+\.pdf)"\s*>\s*([^<]+?)\s*</option>', html)
            added = 0
            for fname, title in opts:
                key = re.sub(r"[^A-Za-z0-9._-]", "_", fname)
                if key in idx["bumper"] or added >= 3:
                    continue
                pdf = get_pdf("lotteryresultdownload.php", "val=" + quote(fname))
                if not pdf:
                    continue
                pages = pdf_to_webp(pdf)
                save_pages(f"{OUT}/bumper/{key}", pages)
                idx["bumper"][key] = {"title": title, "pages": len(pages),
                                      "kb": sum(map(len, pages)) // 1024}
                added += 1
                changed = True
                print("saved bumper", title)
                time.sleep(2)
        except Exception as e:
            print("bumper list failed", e)

    cutoff = (now - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    for day in [d for d in idx["draws"] if d < cutoff]:
        shutil.rmtree(f"{OUT}/results/{day}", ignore_errors=True)
        del idx["draws"][day]
        changed = True

    if changed:
        idx["updated"] = datetime.now(IST).isoformat(timespec="seconds")
        json.dump(idx, open(idx_path, "w"), indent=1)


if __name__ == "__main__":
    sys.exit(main())
    
