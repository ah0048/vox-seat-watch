"""VOX Egypt seat watcher.

Checks Mall of Egypt MAX shows of Avengers: Doomsday (Infinity Vision) and looks for
3 adjacent PREMIUM seats in rows A-F. Sends a summary to Telegram.

Env vars (never hard-code them):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   -> where to send the summary
  DRY_RUN=1                              -> print the summary instead of sending it
Read-only: never selects seats, logs in or pays. Each booking session is abandoned.
"""
import http.cookiejar
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://egy.voxcinemas.com"
MOVIE_URL = BASE + "/movies/avengers-doomsday-infinity-vision"
CINEMA = "Mall of Egypt"
FORMAT = "MAX"
# "around 7 pm": watch shows starting between these times (24h clock, minutes since midnight)
WINDOW = (18 * 60, 20 * 60 + 30)
BACK_ROWS = "ABCDEF"
WANT = 3
UA = "curl/8.5.0"  # the site stalls requests that fake a browser UA; plain curl works
SEAT_RE = re.compile(r'<td class="seat ([^"]*)"[^>]*>\s*<label title="([A-Z])-(\d+)"')


def opener():
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    op.addheaders = [("User-Agent", UA), ("Accept-Language", "en")]
    return op


def get(op, url):
    with op.open(url, timeout=30) as r:
        return r.geturl(), r.read().decode("utf-8", "replace")


def to_minutes(t):
    m = re.match(r"(\d{1,2}):(\d{2})\s*([ap]m)", t.strip(), re.I)
    h, mi, ap = int(m.group(1)), int(m.group(2)), m.group(3).lower()
    return (h % 12 + (12 if ap == "pm" else 0)) * 60 + mi


def list_dates():
    """Every date VOX currently lists for the movie (new days appear on their own)."""
    _, html = get(opener(), MOVIE_URL)
    html = html.replace("&#x3D;", "=")
    return sorted(set(re.findall(r"\?d=(\d{8})", html)))


def discover(date):
    """(time label, booking id or None) for CINEMA/FORMAT shows inside WINDOW on that date."""
    _, html = get(opener(), f"{MOVIE_URL}?d={date}")
    m = re.search(r'<h3 class="highlight">\s*' + re.escape(CINEMA) + r"\s*</h3>(.*?)(?=<h3 class=|\Z)", html, re.S)
    if not m:
        return []
    f = re.search(r"<strong>\s*" + FORMAT + r"\s*</strong>\s*<ol>(.*?)</ol>", m.group(1), re.S)
    if not f:
        return []
    out = []
    for li in re.findall(r"<li[^>]*>(.*?)</li>", f.group(1), re.S):
        t = re.search(r">\s*(\d{1,2}:\d{2}\s*[ap]m)\s*<", li, re.I)
        if not t or not (WINDOW[0] <= to_minutes(t.group(1)) <= WINDOW[1]):
            continue
        b = re.search(r"/booking/(0028-\d+)", li)
        out.append((t.group(1).strip(), b.group(1) if b else None))
    return out


def check_show(booking_id):
    op = opener()
    try:
        final_url, _ = get(op, f"{BASE}/booking/{booking_id}")
    except urllib.error.HTTPError as e:
        if e.code == 404:  # show is sold out / closed: VOX removes its booking page
            return None, []
        raise
    session = re.search(r"/booking/([0-9a-f-]+_" + re.escape(booking_id) + ")", final_url)
    if not session:
        raise RuntimeError(f"no booking session in {final_url}")
    base = f"{BASE}/booking/{session.group(1)}"
    try:
        get(op, base + "/seats/fetch")
        html = ""
        for _ in range(12):
            time.sleep(1.5)
            _, html = get(op, base + "/seats")
            if re.search(r"seat (normal|sold)", html) or "has now sold out" in html:
                break
        else:
            raise RuntimeError("seat map never loaded")
    finally:
        try:
            get(op, base + "/abandon?success_url=%2F")
        except Exception:
            pass
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    is_max = bool(re.search(r"Experience\s*:\s*MAX\b", text))
    if "has now sold out" in html:
        return is_max, []
    free = []
    for cls, row, num in SEAT_RE.findall(html):
        if re.search(r"\bnormal\b", cls):
            free.append((row, int(num), "premium" in cls))
    return is_max, free


def adjacent_premium(free):
    by_row = {}
    for row, num, prem in free:
        if prem and row in BACK_ROWS:
            by_row.setdefault(row, []).append(num)
    found = []
    for row, nums in sorted(by_row.items()):
        nums.sort()
        run = [nums[0]]
        for n in nums[1:] + [None]:
            if n is not None and n == run[-1] + 1:
                run.append(n)
                continue
            if len(run) >= WANT:
                found.append(f"{row}-" + ",".join(str(x) for x in run))
            run = [n] if n is not None else []
    return found


def send_telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30) as r:
        r.read()


def main():
    lines, hits, errors, checked = [], [], 0, 0
    try:
        dates = list_dates()
    except Exception as e:
        dates, errors = [], 1
        lines.append(f"could not read the date list ({type(e).__name__})")
    for date in dates:
        label_date = time.strftime("%a %d %b", time.strptime(date, "%Y%m%d"))
        try:
            shows = discover(date)
        except Exception as e:
            errors += 1
            lines.append(f"{label_date}: could not read showtimes ({type(e).__name__})")
            continue
        for tlabel, bid in shows:
            label = f"{label_date} {tlabel}"
            if bid is None:
                lines.append(f"{label}: sold out or closed")
                continue
            checked += 1
            try:
                is_max, free = check_show(bid)
                if is_max is None:
                    lines.append(f"{label}: not bookable (sold out or closed)")
                    continue
                prem = [f"{r}-{n}" for r, n, p in free if p]
                runs = adjacent_premium(free)
                tag = "" if is_max else " [WARNING: page does not say MAX]"
                lines.append(f"{label}: {len(free)} free, {len(prem)} premium{tag}")
                if runs:
                    hits.append(f"{label}: {'; '.join(runs)}")
            except Exception as e:  # keep going, report the failure
                errors += 1
                lines.append(f"{label}: check failed ({type(e).__name__})")
            time.sleep(3)
    if hits:
        verdict = "FOUND 3 adjacent Premium seats in rows A-F:\n" + "\n".join(hits)
    elif not lines or (errors and not checked):
        verdict = "NO RESULT (could not check any show)"
    else:
        verdict = "NOT FOUND (no 3 adjacent Premium seats in rows A-F)"
    head = f"VOX seat check, {CINEMA} {FORMAT}, shows around 7pm, dates {dates[0] if dates else '?'}-{dates[-1] if dates else '?'}"
    msg = head + "\n" + "\n".join(lines) + "\nResult: " + verdict
    print(msg)
    if os.environ.get("DRY_RUN") != "1":
        send_telegram(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
