"""Records the build adds to the incident registry itself, so the registry stays current between curation passes.

Every hourly build looks at what no registry record explains yet: stories from the last 7 days that at least 3 outlets
covered (or that include the organisation's own notice), and official notices. It asks Workers AI once about each one
(auto_cache.json remembers what it asked) whether it reports a specific cyber incident at a named organisation. The
container cannot use Worker bindings, so it asks through the Worker's /__ai route (CYBER_AI_URL, CYBER_AI_TOKEN).

Accepted answers become records in auto_incidents.json: the incidents.json schema plus "auto": true. Their coverage is
attached exactly like a curated record's. Curated records always win: an automatic record about an organisation that a
curated record covers is dropped, and so is one first reported more than 90 days ago.

Without CYBER_AI_URL and CYBER_AI_TOKEN (local runs, CI), or when the proxy fails, nothing new is asked, the automatic
records already found stay, and a short message goes to the build's errors. This stage never fails the build.
"""
import datetime as dt, hashlib, json, os, re, threading, time, unicodedata, urllib.request
from concurrent.futures import ThreadPoolExecutor

import registry

HERE = os.path.dirname(os.path.abspath(__file__))
AUTO = os.path.join(HERE, "auto_incidents.json")
CACHE = os.path.join(HERE, "auto_cache.json")
MIN_OUTLETS = 3
WINDOW_DAYS = 7
EXPIRE_DAYS = 90
CACHE_DAYS = 15  # longer than the news (10 days) and official notice (14 days) windows
MAX_QUESTIONS = 25  # per build
WORKERS = 4
CALL_TIMEOUT = 30  # seconds per question
BUDGET = 240  # seconds for all questions of one build
MAX_FAILURES = 3  # failed requests before the build stops asking
MAX_TOKENS = 600
MAX_PHRASES = 8
UA = "Mozilla/5.0 (BreachLedger; +research)"

# The vocabulary of incidents.json.
TYPES = ("data breach", "third-party breach", "ransomware", "extortion claim", "crypto exploit", "vulnerability exploitation",
         "supply chain", "DDoS/outage", "state intrusion", "account takeover", "insider leak", "website defacement", "other")
STATUSES = ("confirmed", "investigating", "contained", "claimed")
_TYPE_LIST = ", ".join(TYPES)

SYSTEM = f"""You check news for Cyber, a public register of cyber incidents.
You get one news story or one official notice.
A news story has a lead headline and other headlines. An automatic step grouped the other headlines with the lead headline. Some of them can be about a different event.
Decide if the lead headline, or the notice, reports a real cyber incident at a specific, named organisation.
Examples of incidents: a data breach, a data leak, a ransomware attack, an extortion claim, an intrusion, an account takeover, a DDoS attack, an outage that an attack caused, a crypto theft.
These are not incidents:
- opinion, analysis, research or a study
- a survey, a report or statistics
- a drill or an exercise
- a product launch, a funding round or an acquisition
- general advice or a general warning
- a law, a policy, a regulation or a fine that does not report a new incident
- an arrest, a charge or a sentence that names no victim organisation
- an attack campaign or a threat that names no victim organisation
- market news or price news
- a story that is not about cyber security
Use only the facts in the text that you get. Do not add facts. Write in English.

Reply with one JSON object that has these fields:
reason: Why you decided. Use 20 words or fewer.
incident: true if the text reports such an incident. Otherwise false.
If incident is false, keep reason, set the other text fields to "", set confirmed to false and set match to [].
org: The usual name of the organisation that the incident affected. Do not add legal suffixes such as Inc. or Ltd.
title: One neutral sentence of 20 words or fewer that tells what happened. Start with the name of the organisation.
type: Exactly one of: {_TYPE_LIST}.
sector: The sector of the organisation in one or two lowercase words, for example government, healthcare, retail, finance, education, technology, telecom, transport, energy, manufacturing, crypto, media, insurance or other.
country: The ISO 3166-1 alpha-2 code of the country of the organisation, for example US. Use "" if you do not know it or if the organisation is multinational.
status: Exactly one of these values:
- confirmed: the organisation or an official notice confirms the incident.
- investigating: the organisation says that it investigates the incident.
- contained: the organisation says that the incident is contained or resolved.
- claimed: only attackers, researchers or the press say that the incident happened.
confirmed: true only if the organisation or an official notice confirms the incident, or if 3 or more different outlets report it as fact. Otherwise false.
summary: One or two short sentences in plain English. Use only facts from the text. Do not use em dashes.
match: 2 to 4 short phrases that headlines about this incident will contain. Each phrase is a name of the organisation or contains one: the full name, a common short form or the name in the original language. Do not give general words such as "data breach" or "hackers" as a phrase."""

_FIELDS = (("reason", "string"), ("incident", "boolean"), ("org", "string"), ("title", "string"), ("type", "string"),
           ("sector", "string"), ("country", "string"), ("status", "string"), ("confirmed", "boolean"), ("summary", "string"))
SCHEMA = {"type": "object",
          "properties": {**{k: {"type": t} for k, t in _FIELDS}, "match": {"type": "array", "items": {"type": "string"}}},
          "required": [k for k, _ in _FIELDS] + ["match"], "additionalProperties": False}

# Words that describe incidents in general. A match phrase needs a name besides these.
GENERIC = set("""a an the of on at in and or for to by with from new says said say confirms confirmed reports reported
data breach breaches breached hack hacks hacked hacker hackers hacking cyber cyberattack cyberattacks attack attacks
attacked ransomware leak leaks leaked incident incidents security cybersecurity outage outages ddos malware phishing
exploit exploited exploits vulnerability theft stolen intrusion compromise compromised extortion claim claims
customer customers user users personal information system systems network networks online""".split())
NOT_ORGS = {"unknown", "unnamed", "none", "na", "multiple", "various", "several", "government", "governments", "hackers",
            "users", "customers", "company", "companies", "organisation", "organisations", "organization", "organizations"}
SUFFIXES = {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co", "company", "plc", "group",
            "holdings", "holding", "sa", "ag", "gmbh", "nv", "bv", "spa", "pty", "kk", "the"}


def _p(s):
    s = s.replace("Z", "+00:00")
    if len(s) == 10: s += "T00:00:00+00:00"
    d = dt.datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _iso(d): return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fresh(stamp, now):
    try:
        return _p(stamp) >= now - dt.timedelta(days=CACHE_DAYS)
    except (AttributeError, TypeError, ValueError):
        return False


def _clean(s, limit):
    """One line of plain text: single spaces, no em dashes, no wrapping quotes, at most limit characters."""
    s = re.sub(r"\s*—\s*", ", ", re.sub(r"\s+", " ", str(s))).strip().strip("\"'“”‘’").strip()
    return s if len(s) <= limit else s[:limit - 1].rsplit(" ", 1)[0].rstrip(",;: ") + "…"


def _key(name):
    """An organisation name reduced for comparison: no accents, case, punctuation, brackets or legal suffixes."""
    s = re.sub(r"\(.*?\)", " ", unicodedata.normalize("NFKD", str(name or "")).casefold())
    words = [w for w in re.findall(r"[a-z0-9]+", s.encode("ascii", "ignore").decode()) if w not in SUFFIXES]
    return "".join(words) or re.sub(r"[\W_]+", "", s)


def _matcher(r):
    """(names, regex) that tell whether an organisation name refers to registry record r."""
    names = {k for k in [_key(r.get("org"))] + [_key(m) for m in r.get("match") or []] if k}
    return names, registry.pattern(r)


def _covering(org, pairs):
    """The first record of the (record, matcher) pairs that the organisation name org refers to, or None."""
    key = _key(org)
    return next((r for r, (names, rx) in pairs if key in names or (rx and rx.search(org))), None)


def _named(phrase):
    """True when the phrase contains a name: a word with a capital, a digit or a non-Latin letter that is not a general word."""
    return any(w.casefold() not in GENERIC and any(ch.isupper() or ch.isdigit() or ord(ch) > 0x24f for ch in w)
               for w in re.findall(r"[^\W_]+(?:['’.&-][^\W_]+)*", phrase))


def _common_words(news):
    """Words that headlines use in lower case: ordinary words, which make poor match phrases on their own."""
    words = set()
    for n in news:
        for o in [n] + (n.get("outlets") or []):
            words.update(re.findall(r"(?<![\w'’.&-])[a-z][a-z0-9'’-]*", o.get("title") or ""))
    return words


def _phrases(raw, common):
    out, seen = [], set()
    for p in raw:
        p = _clean(p, 80)
        low = p.casefold()
        if not 3 <= len(p) <= 60 or low in seen or not _named(p): continue
        if " " not in p and low in common: continue  # "Target" or "Ring" would also find "hackers target" or "a ransomware ring"
        seen.add(low)
        out.append(p)
    return out


def parse(answer, texts, common=frozenset()):
    """Registry fields from a model answer, or None when it is not an incident or does not hold up.

    texts are the headlines (or the notice) of the question. The match phrases must find at least one of them, or the
    new record would not claim its own story.
    """
    if not isinstance(answer, dict) or answer.get("incident") is not True or not isinstance(answer.get("confirmed"), bool):
        return None
    f = {k: answer.get(k) for k in ("org", "title", "type", "sector", "country", "status", "summary")}
    match = answer.get("match")
    if not all(isinstance(v, str) for v in f.values()) or not isinstance(match, list) or not all(isinstance(m, str) for m in match):
        return None
    org, title, summary = _clean(f["org"], 80), _clean(f["title"], 200), _clean(f["summary"], 500)
    kind = next((t for t in TYPES if t.casefold() == f["type"].strip().casefold()), None)
    status = f["status"].strip().casefold()
    if len(org) < 2 or _key(org) in NOT_ORGS or len(title) < 12 or len(summary) < 20 or kind is None or status not in STATUSES:
        return None
    phrases = _phrases([org] + match, common)[:4]
    rx = registry.pattern({"match": phrases}) if phrases else None
    if rx is None or not any(rx.search(t) for t in texts):
        return None
    sector, country = _clean(f["sector"], 40).casefold(), f["country"].strip().upper()
    return {"org": org, "title": title, "type": kind, "sector": sector if re.fullmatch(r"[a-z][a-z &/-]*", sector) else "other",
            "country": country if re.fullmatch(r"[A-Z]{2}", country) else None,
            "status": status if answer["confirmed"] else "claimed", "summary": summary, "match": phrases}


# ---------------------------------------------------------------- candidates
def _line(o):
    return f"{o.get('source')}, {o['date'][:10]}: {o['title'][:200]}" + (f" (original: {o['title_orig'][:200]})" if o.get("title_orig") else "")


def _story(n, keys):
    outlets = n.get("outlets") or [{"source": n["source"], "url": n["url"], "date": n["date"], "title": n["title"]}]
    others = sorted((o for o in outlets if o.get("url") != n["url"]), key=lambda o: o["date"])
    lines = [f"News story. Outlets that covered it: {n.get('n_outlets', len(outlets))}.", "Lead headline: " + _line(n)]
    if n.get("summary"): lines.append("Lead summary: " + _clean(n["summary"], 300))
    if n.get("disclosure"): lines.append("One of the links is the organisation's own notice.")
    if others: lines += ["Other headlines:"] + ["- " + _line(o) for o in others[:8]]
    return {"keys": keys, "date": n["date"], "rank": n.get("n_outlets", 1), "news": True, "prompt": "\n".join(lines),
            "texts": [o.get("title", "") + " | " + o.get("title_orig", "") for o in [n] + outlets],
            "sources": [{"label": _clean(f"{o.get('source')}: {o['title']}", 200), "url": o["url"]} for o in [n] + others if o.get("url")][:5]}


def _notice_key(o):
    return f"{o['url']}#{_key(o['org'])}"  # some registers share one URL between notices


def _notice(o):
    head = f"Press report listed by {o['source']}" if o.get("kind") == "press-attack" else f"Official notice from {o['source']}"
    lines = [f"{head}, dated {o['date'][:10]}.", f"Organisation: {o['org']}", f"Title: {o['title']}"]
    if o.get("summary"): lines.append("Details: " + _clean(o["summary"], 300))
    if o.get("count"): lines.append(f"People affected: {o['count']:,}")
    if o.get("breach_date"): lines.append(f"Breach date: {o['breach_date']}")
    return {"keys": [_notice_key(o)], "date": o["date"], "rank": 1 + len(o.get("also") or []), "news": False,
            "prompt": "\n".join(lines), "texts": [o["org"] + " " + o.get("title", "")],
            "sources": [{"label": _clean(f"{o['source']}: {o['title']}", 200), "url": o["url"]}]}


def _asked(cache, key):
    """True when the question had an answer. A failed request leaves {"fails": n}: the question is asked again, and after
    a second failure only once the new questions are done, so one bad story cannot hold up the rest."""
    return key in cache and "fails" not in cache[key]


def candidates(unmatched, records, notices, cache, now):
    """What to ask about, most covered first: recent stories (3+ outlets, or with the organisation's own notice) and
    official notices that no record claims and that had no answer before."""
    since = now - dt.timedelta(days=WINDOW_DAYS)
    out = []
    for n in unmatched:
        if (n.get("n_outlets", 1) < MIN_OUTLETS and not n.get("disclosure")) or _p(n["date"]) < since: continue
        keys = list(dict.fromkeys([n["url"]] + [o["url"] for o in n.get("outlets") or [] if o.get("url")]))
        if not any(_asked(cache, k) for k in keys): out.append(_story(n, keys))
    fresh = [o for o in notices if o.get("url") and o.get("org") and not _asked(cache, _notice_key(o))]
    if fresh: out += [_notice(o) for o in registry.unmatched_notices(records, fresh)]
    for c in out:
        c["fails"] = cache.get(c["keys"][0], {}).get("fails", 0)
    out.sort(key=lambda c: (max(c["fails"] - 1, 0), -c["rank"], not c["news"], -_p(c["date"]).timestamp()))
    return out


# ---------------------------------------------------------------- questions
def _post(url, token, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=CALL_TIMEOUT) as r:
        return json.loads(r.read())


def ask(cands, url, token, system=SYSTEM, schema=SCHEMA, max_tokens=MAX_TOKENS, budget=BUDGET):
    """[(candidate, answer, error)] in candidate order. answer is a dict when the model replied, error a string when the
    request failed; both are None for candidates left for the next build (time budget used up, or too many failures).
    The defaults ask about incidents; xcurate.py passes its own prompt, schema, output cap and time budget."""
    end, failed, lock = time.monotonic() + budget, [0], threading.Lock()

    def one(c):
        with lock:
            if failed[0] >= MAX_FAILURES: return c, None, None
        if time.monotonic() > end: return c, None, None
        try:
            answer = _post(url, token, {"messages": [{"role": "system", "content": system}, {"role": "user", "content": c["prompt"]}],
                                        "response_format": {"type": "json_schema", "json_schema": schema},
                                        "max_tokens": max_tokens})["response"]
        except Exception as e:  # network, HTTP status, timeout, or a reply without a response
            with lock: failed[0] += 1
            return c, None, f"{type(e).__name__}: {e}"[:160]
        if isinstance(answer, str):
            try: answer = json.loads(answer)
            except ValueError: answer = None
        return c, answer if isinstance(answer, dict) else {}, None

    with ThreadPoolExecutor(min(WORKERS, len(cands))) as pool:
        return list(pool.map(one, cands))


# ---------------------------------------------------------------- records
def _usable(r):
    """An automatic record from the state file that registry.attach can work with."""
    try:
        return (isinstance(r, dict) and isinstance(r.get("id"), str) and bool(r["id"]) and isinstance(r.get("org"), str)
                and isinstance(r.get("match"), list) and all(isinstance(m, str) for m in r["match"])
                and isinstance(r.get("sources"), list) and isinstance(r.get("updates"), list)
                and all(isinstance(u, dict) and isinstance(u.get("date"), str) for u in r["updates"])
                and bool(_p(r["first_reported"])))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _record(f, c):
    return {"id": None, "org": f["org"], "title": f["title"], "first_reported": c["date"], "event_date": None,
            "type": f["type"], "sector": f["sector"], "country": f["country"], "records": None, "usd": None,
            "status": f["status"], "actor": None, "vector": None, "summary": f["summary"], "match": f["match"],
            "sources": c["sources"][:5], "updates": [], "auto": True}


def _merge(r, f, c):
    """Fold another question about the same organisation into record r, so its next attach claims that story too."""
    finds = lambda p: any(registry.pattern({"match": [p]}).search(t) for t in c["texts"])
    have = {m.casefold() for m in r["match"]}
    r["match"] = (r["match"] + [p for p in sorted(f["match"], key=lambda p: not finds(p)) if p.casefold() not in have])[:MAX_PHRASES]
    if _p(c["date"]) < _p(r["first_reported"]): r["first_reported"] = c["date"]
    urls = {s["url"] for s in r["sources"]}
    r["sources"] += [s for s in c["sources"] if s["url"] not in urls][:max(0, 5 - len(r["sources"]))]


def _new_id(r, taken):
    slug = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", r["org"]).encode("ascii", "ignore").decode().lower())
    slug = slug.strip("-")[:50].strip("-") or hashlib.sha1(r["org"].encode()).hexdigest()[:8]
    base = rid = f"auto-{slug}-{r['first_reported'][:10]}"
    n = 2
    while rid in taken:
        rid, n = f"{base}-{n}", n + 1
    taken.add(rid)
    return rid


def _apply(results, cur, auto, cache, stamp, common, taken):
    """Turn answers into new records, or into extra match phrases on automatic records about the same organisation.
    Every answer is remembered, so no story is asked about twice; a failed request only counts against the story, so it
    waits behind new questions next time. Returns (added, extended)."""
    added, extended, done, matchers = [], {}, [], {}

    def matcher(r):
        if id(r) not in matchers: matchers[id(r)] = _matcher(r)
        return r, matchers[id(r)]

    for c, answer, error in results:
        if error: cache[c["keys"][0]] = {"t": stamp, "fails": c["fails"] + 1}
        if answer is None: continue  # failed or not asked: ask again next build
        why = _clean(answer["reason"], 160) if isinstance(answer.get("reason"), str) else ""
        f = parse(answer, c["texts"], common)
        if f is None:
            done.append((c, None, why if answer.get("incident") is False else "invalid answer"))
            continue
        same = _covering(f["org"], cur)
        if same is not None:  # curated records win
            done.append((c, same, why))
            continue
        r = _covering(f["org"], [matcher(r) for r in auto + added])
        if r is None:
            r = _record(f, c)
            added.append(r)
        else:
            _merge(r, f, c)
            matchers.pop(id(r), None)
            if r["id"]: extended[r["id"]] = r
        done.append((c, r, why))
    for r in added:  # ids last: a merge can move first_reported earlier
        r["id"] = _new_id(r, taken)
    for c, r, why in done:
        cache[c["keys"][0]] = {"t": stamp, "id": r and r["id"], "why": why}
        for k in c["keys"][1:]: cache.setdefault(k, {"t": stamp})
    return added, list(extended.values())


def _read(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, obj, **kw):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, **kw)
    os.replace(path + ".tmp", path)


def attach(reg, news, notices, now, errors, auto_path=AUTO, cache_path=CACHE, env=None):
    """registry.attach over the curated records in reg plus the automatic ones, after adding automatic records for what
    no record explains yet. Returns (records, unmatched_news) like registry.attach."""
    env = os.environ if env is None else env
    curated = list(reg.get("incidents", []))
    try:
        cur = [(r, _matcher(r)) for r in curated]
        taken = {r.get("id") for r in curated}
        stored = registry.load_auto(auto_path)
        horizon = now - dt.timedelta(days=EXPIRE_DAYS)
        auto = [r for r in stored if _usable(r) and _p(r["first_reported"]) >= horizon
                and r["id"] not in taken and _covering(r["org"], cur) is None]
    except Exception as e:
        errors.append(f"autocurate: {type(e).__name__}: {e}"[:200])
        return registry.attach(reg, news, notices, now)
    recs, unmatched = registry.attach(dict(reg, incidents=curated + auto), news, notices, now)
    try:
        t0, stamp = time.time(), _iso(now)
        raw = _read(cache_path, {})
        raw = raw if isinstance(raw, dict) else {}
        cache = {k: v for k, v in raw.items() if isinstance(v, dict) and _fresh(v.get("t"), now)}
        cands = candidates(unmatched, curated + auto, notices, cache, now)[:MAX_QUESTIONS]
        url, token = env.get("CYBER_AI_URL"), env.get("CYBER_AI_TOKEN")
        results = ask(cands, url, token) if cands and url and token else []
        if cands and not (url and token):
            errors.append(f"autocurate: CYBER_AI_URL and CYBER_AI_TOKEN are not set; {len(cands)} stories and notices not checked")
        added, extended = _apply(results, cur, auto, cache, stamp, common=_common_words(news),
                                 taken=taken | {r["id"] for r in auto})
        failures = [e for _, _, e in results if e]
        left = sum(1 for _, a, e in results if a is None and not e)
        if failures or left:
            errors.append(f"autocurate: {len(failures)} of {len(results)} checks failed, {left} left for the next build"
                          + (f" ({failures[-1]})" if failures else ""))
        if added or extended:
            fresh = added + extended
            more, rest = registry.attach({"incidents": fresh}, news, notices, now)
            ids, still = {r["id"] for r in fresh}, {n["url"] for n in rest}
            recs = sorted([r for r in recs if r["id"] not in ids] + more, key=lambda r: r["latest"], reverse=True)
            unmatched = [n for n in unmatched if n["url"] in still]
        final = sorted(auto + added, key=lambda r: _p(r["first_reported"]), reverse=True)
        if added or extended or final != stored:
            _write(auto_path, {"updated": stamp, "incidents": final}, indent=1)
        if results or len(cache) != len(raw):
            _write(cache_path, cache, separators=(",", ":"))
        print(f"autocurate: {len(cands)} to check, {sum(a is not None for _, a, _ in results)} answered, {len(added)} added, "
              f"{len(extended)} extended, {len(final)} automatic records, {time.time() - t0:.0f}s", flush=True)
    except Exception as e:
        errors.append(f"autocurate: {type(e).__name__}: {e}"[:200])
    return recs, unmatched
