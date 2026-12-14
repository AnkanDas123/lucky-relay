"""Read ticket numbers from the saved result images into docs/numbers.json,
and fill in missing past draws a few at a time."""
import json, os, random, re
from datetime import datetime, timedelta
from PIL import Image
import pytesseract
import fetch_results as F

NUMS = "docs/numbers.json"
BACKFILL_PER_RUN = 12


def lines(im, scale, psm):
    """OCR text lines of an image enlarged by `scale`."""
    c = im.resize((im.width * scale, im.height * scale), Image.LANCZOS)
    return pytesseract.image_to_string(c, config=f"--psm {psm}").splitlines()


def parse(im, scale):
    """One reading of a sheet. Rows are found by shape, so layouts may shift."""
    w, h = im.size
    top = im.crop((0, int(.17 * h), w, int(.54 * h)))
    right = top.crop((int(.355 * w), 0, int(.97 * w), top.height))
    bottom = im.crop((0, int(.74 * h), w, int(.945 * h)))
    out = {}
    # first prize banner: try a few heights, take the first that reads cleanly
    for y0, y1 in ((.232, .283), (.222, .273), (.24, .29)):
        banner = im.crop((int(.45 * w), int(y0 * h), int(.81 * w), int(y1 * h)))
        m = re.search(r"(\d{2})\s?([A-Z])\s*(\d{5})", " ".join(lines(banner, scale, 7)))
        if m:
            out["series"], out["first"] = m[1] + m[2], m[3]
            break
    five, four = [], []
    for line in lines(right, scale, 6):
        t = line.split()
        for n, found in ((5, five), (4, four)):
            hit = [x for x in t if re.fullmatch(r"\d{%d}" % n, x)]
            if len(hit) == 5:
                found.extend(hit)
    out["p2"] = five
    out["p3"], out["p4"] = four[:10], four[10:]
    out["p5"] = [x for line in lines(bottom, scale, 6)
                 for x in re.findall(r"\b\d{4}\b", line)]
    return out


def read(path):
    """Return the numbers. Every field needs two readings that agree."""
    im = Image.open(path).convert("L")
    want = {"series": 3, "first": 5, "p2": 10, "p3": 10, "p4": 10, "p5": 100}
    seen, out = {k: [] for k in want}, {}
    for scale in (3, 4, 5, 2, 6):
        r = parse(im, scale)
        for key, n in want.items():
            v = r.get(key, "")
            if isinstance(v, list):
                v = sorted(v)
            if key not in out and len(v) == n:
                if v in seen[key]:
                    out[key] = v
                seen[key].append(v)
        if len(out) == len(want):
            return out
    print("  unreadable:", [k for k in want if k not in out])
    return None


def backfill(idx):
    """Fetch up to BACKFILL_PER_RUN missing draws from the last KEEP_DAYS."""
    now = datetime.now(F.IST)
    missing = [(now - timedelta(days=back), i)
               for back in range(2, F.KEEP_DAYS) for i in range(3)]
    missing = [(d, i) for d, i in missing
               if str(i) not in idx["draws"].get(d.strftime("%Y-%m-%d"), {})]
    # random pick, so dates the site no longer serves can't block the others
    picks = random.sample(missing, min(BACKFILL_PER_RUN, len(missing)))
    return sum(F.try_slot(idx, d, i) for d, i in picks)


def main():
    idx = json.load(open("docs/index.json"))
    if os.environ.get("WAIT_MINUTES", "0") == "0" and backfill(idx):
        idx["updated"] = datetime.now(F.IST).isoformat(timespec="seconds")
        json.dump(idx, open("docs/index.json", "w"), indent=1)
    try:
        nums = json.load(open(NUMS))
    except Exception:
        nums = {}
    keep = {}
    for day, slots in idx["draws"].items():
        for i in slots:
            key = f"{day}_{i}"
            val = nums.get(key)
            if not val:
                print("reading", key)
                val = read(f"docs/results/{day}/{i}/p1.webp")
            if val:
                keep[key] = val
    json.dump(keep, open(NUMS, "w"), separators=(",", ":"), sort_keys=True)
    print("numbers ready for", len(keep), "draws")


if __name__ == "__main__":
    main()
