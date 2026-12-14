"""Recent posts of the X accounts in x_accounts.json, read from X's logged-out profile pages.

A logged-out visit to https://x.com/<handle> gets a page that already holds the account's 5 newest original posts
(X leaves out replies and reposts), as the result of X's GraphQL query UserOriginalsTimeline. Every build reads the
page of each security firm, investigator and media account, about one page a second, and keeps the posts of the last
7 days. Official accounts belong to the affected organisations and aggregators repost leak-site claims, so neither is
read. (X's guest API for timelines, UserTweets, gives logged-out callers an account's most-liked posts rather than its
newest, so it is of no use here.)

No account or key is needed, but X can change or block these pages without notice, for example for Cloudflare's
addresses. When more than half of the accounts give no posts, one line goes to the build's errors. The stage returns
what it has read and never fails the build.

x_fetch_state.json keeps, per account, the newest post seen. When an account's page holds no post as old as that one,
the account posted more than 5 times between two builds and some posts were missed: the build log names the account
and the state file counts such gaps.
"""
import datetime as dt, html, json, os, re, time, urllib.error

from autocurate import _iso, _p, _read, _write
from xscore import post_time

HERE = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS = os.path.join(HERE, "x_accounts.json")
STATE = os.path.join(HERE, "x_fetch_state.json")
ROLES = ("security", "investigator", "media")  # read in this order, so a time limit drops media accounts first
WINDOW_DAYS = 7
BUDGET = 180  # seconds for all pages of one build
PACE = 1.0  # seconds from the start of one request to the next
TIMEOUT = 20  # seconds per page
BACKOFF = 10  # seconds to wait after HTTP 429 before the one retry
MAX_EMPTY = 5  # accounts in a row without posts before the build stops reading
_VALUE = re.compile(r'kind:0,value:')  # a settled query in the page's stream: $R[n]={kind:0,value:"<JSON>"}


def handles(path=ACCOUNTS):
    """[(handle, role)] of the accounts to read, security firms first, then investigators, then media."""
    with open(path, encoding="utf-8") as f:
        accounts = json.load(f)
    out, seen = [], set()
    for role in ROLES:
        for handle, r in accounts.items():
            if r == role and not handle.startswith("_") and handle.casefold() not in seen:
                seen.add(handle.casefold())
                out.append((handle, role))
    return out


def _results(page):
    """Every GraphQL result embedded in a profile page; the page holds each as a JavaScript string of JSON after
    kind:0,value: (a profile page has three: two of the user, one with the timeline)."""
    decode = json.JSONDecoder().raw_decode
    for m in _VALUE.finditer(page):
        try:
            yield json.loads(decode(page, m.end())[0])
        except (TypeError, ValueError):  # not a JSON string
            continue


def _entries(o):
    """(entry, pinned) for every entry of every timeline in a GraphQL result."""
    if isinstance(o, dict):
        if not isinstance(o.get("instructions"), list):
            for v in o.values(): yield from _entries(v)
            return
        for i in o["instructions"]:
            if not isinstance(i, dict): continue
            if isinstance(i.get("entry"), dict): yield i["entry"], True  # TimelinePinEntry: the pinned post
            for e in i.get("entries") or []: yield e, False
    elif isinstance(o, list):
        for v in o: yield from _entries(v)


def _tweets(o):
    """The tweet results in a timeline entry: one, or several for a thread."""
    if isinstance(o, dict):
        if "tweet_results" in o:
            r = (o["tweet_results"] or {}).get("result") or {}
            yield (r.get("tweet") or {}) if r.get("__typename") == "TweetWithVisibilityResults" else r
            return
        for v in o.values(): yield from _tweets(v)
    elif isinstance(o, list):
        for v in o: yield from _tweets(v)


def _post(r, handle, role):
    """{"id", "handle", "role", "created_at", "text", "url"} of a tweet result, or None when another account wrote it.
    The text is the full text of a long post, with its t.co links expanded."""
    pid = r.get("rest_id")
    user = ((r.get("core") or {}).get("user_results") or {}).get("result") or {}
    author = (user.get("core") or {}).get("screen_name") or handle
    if not (isinstance(pid, str) and pid.isdigit()) or author.casefold() != handle.casefold():
        return None
    note = (((r.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result")) or {}
    text = note.get("text") or (r.get("details") or {}).get("full_text") or ""
    for u in (r.get("url_entities") or []) + ((note.get("entity_set") or {}).get("urls") or []):
        if u.get("url") and u.get("expanded_url"):
            text = text.replace(u["url"], u["expanded_url"])
    url = f"https://x.com/{author}/status/{pid}"
    return {"id": pid, "handle": author, "role": role, "created_at": post_time({"url": url}),
            "text": html.unescape(text).strip(), "url": url}


def parse(page, handle, role, now):
    """(posts of the last 7 days, ids of all unpinned posts) on an account's profile page."""
    since, posts, ids = now - dt.timedelta(days=WINDOW_DAYS), {}, []
    for result in _results(page):
        for entry, pinned in _entries(result):
            for r in _tweets(entry):
                p = _post(r, handle, role)
                if p is None: continue
                if not pinned: ids.append(p["id"])
                if _p(p["created_at"]) >= since: posts[p["id"]] = p
    return list(posts.values()), ids


def _page(get, handle):
    url = "https://x.com/" + handle
    try:
        return get(url, TIMEOUT).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code != 429: raise
    time.sleep(BACKOFF)  # X asks us to slow down: wait once, then try again
    return get(url, TIMEOUT).decode("utf-8", "replace")


def collect(now, get, errors, accounts_path=ACCOUNTS, state_path=STATE):
    """Posts of the last 7 days of the accounts in x_accounts.json, newest first. get(url, timeout) returns the body
    of a page or raises; build_data.py passes its own."""
    t0, posts = time.monotonic(), {}
    try:
        todo = handles(accounts_path)
        raw = _read(state_path, {})
        old = raw.get("accounts") if isinstance(raw, dict) and isinstance(raw.get("accounts"), dict) else {}
        state = {h: old[h] if isinstance(old.get(h), dict) else {} for h, _ in todo}
        empty, gaps, read, run, why, last = [], [], 0, 0, "", None
        for handle, role in todo:
            if run >= MAX_EMPTY or time.monotonic() - t0 > BUDGET: break
            if last is not None: time.sleep(max(0.0, last + PACE - time.monotonic()))
            last, read = time.monotonic(), read + 1
            try:
                found, ids = parse(_page(get, handle), handle, role, now)
                reason = "" if ids else "no posts on the page"
            except Exception as e:  # HTTP status, network, timeout, or a page that X changed
                found, ids, reason = [], [], f"{type(e).__name__}: {e}"
            s = state[handle]
            if not ids:
                empty.append(handle)
                run, why, s["empty"] = run + 1, reason, s.get("empty", 0) + 1
                continue
            run, s["empty"] = 0, 0
            newest = str(s.get("newest") or "")
            if newest.isdigit() and int(min(ids, key=int)) > int(newest):
                gaps.append(handle)
                s["gaps"] = s.get("gaps", 0) + 1
            s["newest"] = max(ids + ([newest] if newest.isdigit() else []), key=int)
            posts.update((p["id"], p) for p in found)
        left = len(todo) - read
        if len(empty) * 2 > read:
            errors.append(f"xfetch: {len(empty)} of {read} X accounts read gave no posts (last: {why[:100]})"
                          + (f", {left} not read" if left else "") + "; X may block this server or have changed its pages")
        elif run >= MAX_EMPTY:
            errors.append(f"xfetch: stopped after {MAX_EMPTY} X accounts in a row gave no posts (last: {why[:100]}); "
                          f"{left} of {len(todo)} not read")
        elif left:
            errors.append(f"xfetch: time limit reached; {left} of {len(todo)} X accounts not read")
        _write(state_path, {"updated": _iso(now), "accounts": state}, indent=1)
        print(f"xfetch: {read} of {len(todo)} accounts read, {len(posts)} posts in {WINDOW_DAYS} days"
              + (f"; no posts: {', '.join(empty)}" if empty else "") + (f"; posts missed: {', '.join(gaps)}" if gaps else "")
              + f"; {time.monotonic() - t0:.0f}s", flush=True)
    except Exception as e:
        errors.append(f"xfetch: {type(e).__name__}: {e}"[:200])
    return sorted(posts.values(), key=lambda p: int(p["id"]), reverse=True)
