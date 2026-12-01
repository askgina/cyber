"""X signals that the build adds itself from the posts that xfetch.py reads, so the X panel stays current between
curation passes.

Every hourly build looks at the posts of the last 7 days that it has not checked yet. A post without a word about an
attack (hack, exploit, breach, leak, ransomware and the like, in English and some other languages) is not checked.
Workers AI gets the others, up to 4 in one question, through the Worker's /__ai route like autocurate.py, and decides
for each one whether it reports a specific cyber incident at a named organisation or project. x_cache.json remembers
the posts it answered for, and the posts that still wait for an answer because a question failed or the build ran out
of questions or time.

A post about an incident joins the signal about the same project: a signal in x_signals.json or one that the build
added, whose project or aliases name it and whose posts are no more than 90 days away from it. Otherwise it starts a
new signal. The signals that the build adds are kept in x_auto_signals.json: the x_signals.json schema plus
"auto": true. The role of each post's account comes from x_accounts.json, not from the model. Curated signals win:
posts about the project of a curated signal are kept as an automatic signal with the curated project's name, and each
build folds that signal into the curated one for scoring. x_signals.json itself never changes. An automatic signal
goes when its newest post is more than 90 days old.

Without CYBER_AI_URL and CYBER_AI_TOKEN (local runs, CI), or when the proxy fails, nothing new is asked, the signals
already found stay, and a short message goes to the build's errors. This stage never fails the build.
"""
import datetime as dt, json, os, re, time, unicodedata

from autocurate import NOT_ORGS, _clean, _fresh, _iso, _key, _p, _read, _write, ask
from xscore import post_time

HERE = os.path.dirname(os.path.abspath(__file__))
AUTO = os.path.join(HERE, "x_auto_signals.json")
CACHE = os.path.join(HERE, "x_cache.json")
WINDOW_DAYS = 7  # xfetch.py reads no older posts
EXPIRE_DAYS = 90  # also the longest time between two posts of one signal
MAX_QUESTIONS = 60  # per build
BATCH = 4  # posts per question
BATCH_BYTES = 14000  # posts per question as sent; with the instructions, a request stays under the 24 KB of /__ai
MAX_TEXT = 1000  # characters of a post in a question
BUDGET = 150  # seconds for all questions of one build
MAX_TOKENS = 1024  # the most that /__ai allows
MAX_ALIASES = 8

# The vocabulary of x_signals.json and xscore.py.
CATEGORIES = ("breach", "crypto", "outage", "ransomware", "vulnerability")
STANCES = ("report", "update", "confirm", "speculation", "postmortem", "deny")
EVIDENCE = ("onchain", "link", "screenshot", "none")

# Words of posts about an attack. Most posts of news accounts have none of them, and are not worth a question.
ATTACK = re.compile(
    r"hack|exploit|drain|breach|leak|ransom|attack|stole|theft|thief|compromis|phish|malware|ddos|outage|incident|"
    r"vulnerab|cve-\d|zero-day|0-?day|backdoor|intrusion|extort|unauthori[sz]ed|cyber|suspicious|scam|rug ?pull|exposed|"
    r"不正アクセス|漏え?い|漏洩|流出|ランサム|攻撃|ハッキング|해킹|유출|랜섬|사이버|침해|黑客|骇客|攻击|被盗|漏洞|泄露|勒索|"
    r"hackeo|ciberataque|filtraci[oó]n|brecha|vazamento|cyberattaque|piratage|fuite de donn|attacco informatico|"
    r"violazione|datenleck|datenpanne|siber|sızıntı", re.I)

SYSTEM = """You check posts on X for Cyber, a public register of cyber incidents.
You get numbered posts. Each post has the account that wrote it, the time and the text.
For each post, decide if it reports a specific cyber incident at a specific, named organisation or project.
Examples of incidents: a hack, an exploit, a drained protocol or wallet, a crypto theft, a data breach, a data leak, a ransomware attack, a claim by a ransomware or extortion group against a named victim, an outage that an attack caused, a DDoS attack, a vulnerability that attackers exploit at a named victim.
These are not incidents:
- market news, prices, trading, token unlocks, whale movements or large transfers
- general advice, tips or warnings, or a scam or phishing alert that names no victim organisation
- threat research, malware analysis or an attack campaign that names no victim organisation
- a vulnerability, a patch or an advisory that names no victim
- an advertisement, a product launch, a job post, an event or a podcast
- a look back at an old incident, a list of incidents, or loss statistics for a month or a year
- an arrest, a charge, a lawsuit or a sentence that reports no new incident
- a post that is not about cyber security
Use only the facts in the post. Do not add facts. Write in English.

Reply with one JSON object. Its field posts is a list with one item for each post, in the order of the posts. Each item has these fields:
n: The number of the post.
reason: Why you decided. Use 12 words or fewer.
incident: true if the post reports such an incident. Otherwise false.
If incident is false, keep n and reason, set the other text fields to "", set aliases to [] and set amount_usd_claimed to 0.
project: The usual name of the organisation or project that the incident affected. Do not add legal suffixes such as Inc. or Ltd.
aliases: 0 to 3 other names of the organisation or project as the post writes them, for example a short form, an X handle without the @, a token ticker or the name in another language.
category: Exactly one of these values:
- crypto: a theft from, or an exploit of, a crypto project, exchange or wallet.
- breach: a data breach, a data leak, an intrusion or an account takeover.
- ransomware: a ransomware attack, or a claim by a ransomware or extortion group.
- outage: an outage that an attack caused, or a DDoS attack.
- vulnerability: a vulnerability that attackers exploit at the named organisation.
subject: One neutral sentence of 15 words or fewer that tells what happened. Start with the name of the organisation or project.
claim: One or two short sentences with the facts in the post. Say who reports them. Do not use em dashes.
amount_usd_claimed: The loss in US dollars as a number, only if the post gives it in dollars. Do not convert other currencies or tokens. Otherwise 0.
stance: Exactly one of these values:
- report: the post reports the incident.
- update: the post adds news about an incident that is already known, for example fund movements, recovered funds or arrests.
- confirm: the post quotes the affected organisation when it confirms the incident.
- speculation: the post guesses, asks or repeats a rumour.
- postmortem: the post explains in detail how the incident happened.
- deny: the post says that the incident did not happen.
evidence: Exactly one of these values:
- onchain: the post gives transaction hashes, wallet addresses or links to a block explorer.
- link: the post links to a source, for example an article, a statement or a notice.
- screenshot: the post says that it shows a screenshot or an image of the evidence.
- none: none of these.
note: What this post adds, in 20 words or fewer. Do not use em dashes."""

_ITEM = {"n": "integer", "reason": "string", "incident": "boolean", "project": "string", "aliases": "array",
         "category": "string", "subject": "string", "claim": "string", "amount_usd_claimed": "number", "stance": "string",
         "evidence": "string", "note": "string"}
SCHEMA = {"type": "object", "required": ["posts"], "additionalProperties": False, "properties": {"posts": {
    "type": "array", "items": {"type": "object", "required": list(_ITEM), "additionalProperties": False, "properties": {
        k: {"type": t, "items": {"type": "string"}} if t == "array" else {"type": t} for k, t in _ITEM.items()}}}}}


# ---------------------------------------------------------------- answers
def _squash(s):
    """Text reduced for finding a name in it: no accents, case, spaces or punctuation; any script."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKD", s).casefold())


def _names(project, raw):
    """The model's other names for the project: cleaned, at most 3, none the same as the project or each other."""
    out, keys = [], {_key(project)}
    for a in raw:
        a = _clean(a, 60)
        k = _key(a)
        if k and k not in keys and k not in NOT_ORGS:
            keys.add(k)
            out.append(a)
    return out[:3]


def parse(item, post):
    """Signal fields from the model's answer about one post, or None when the post reports no incident or the answer
    does not hold up. The project, or one of its other names, must occur in the post: otherwise the model made it up."""
    if not isinstance(item, dict) or item.get("incident") is not True:
        return None
    f = {k: item.get(k) for k in ("project", "category", "subject", "claim", "stance", "evidence", "note")}
    aliases, amount = item.get("aliases"), item.get("amount_usd_claimed")
    if (not all(isinstance(v, str) for v in f.values()) or not isinstance(aliases, list)
            or not all(isinstance(a, str) for a in aliases)
            or (amount is not None and (isinstance(amount, bool) or not isinstance(amount, (int, float))))):
        return None
    project, subject, claim = _clean(f["project"], 80), _clean(f["subject"], 200), _clean(f["claim"], 500)
    category, stance, evidence = (f[k].strip().casefold() for k in ("category", "stance", "evidence"))
    if (len(project) < 2 or _key(project) in NOT_ORGS or category not in CATEGORIES or stance not in STANCES
            or evidence not in EVIDENCE or len(subject) < 12 or len(claim) < 20):
        return None
    aliases, text = _names(project, aliases), _squash(post["text"])
    if not any(len(n) >= 2 and n in text for n in map(_squash, [project] + aliases)):
        return None
    return {"project": project, "aliases": aliases, "category": category, "subject": subject, "claim": claim,
            "amount_usd_claimed": round(amount) if amount is not None and 1 <= amount < 1e13 else None,
            "stance": stance, "evidence": evidence, "note": _clean(f["note"], 200) or subject}


# ---------------------------------------------------------------- questions
def _waiting(v):
    """True when a cache entry is a post that still waits for an answer."""
    p = v.get("post")
    try:
        return (isinstance(p, dict) and all(isinstance(p.get(k), str) for k in ("id", "handle", "role", "text", "url"))
                and p["id"].isdigit() and isinstance(v.get("fails"), int) and bool(_p(p["created_at"])))
    except (AttributeError, TypeError, ValueError):
        return False


def candidates(posts, cache, now, stamp):
    """The posts to ask about, as cache entries: new posts with a word about an attack (added to cache) and the posts
    still waiting for an answer. Fewest failed questions first, then security firms and investigators before media,
    then newest first."""
    since = now - dt.timedelta(days=WINDOW_DAYS)
    for p in posts:
        if p["id"] not in cache and ATTACK.search(p["text"]):
            cache[p["id"]] = {"t": stamp, "post": p, "fails": 0}
    out = []
    for k, v in list(cache.items()):
        if "post" not in v: continue
        if _waiting(v) and _p(v["post"]["created_at"]) >= since: out.append(v)
        else: del cache[k]  # too old to show, or not a post
    out.sort(key=lambda v: (max(v["fails"] - 1, 0), v["post"]["role"] == "media", -int(v["post"]["id"])))
    return out


def _block(p):
    return f"Account: @{p['handle']}\nTime: {p['created_at'][:16].replace('T', ' ')} UTC\nText: {_clean(p['text'], MAX_TEXT)}"


def _batches(cands):
    """Questions of up to BATCH posts, whose posts take at most BATCH_BYTES as sent."""
    groups, size = [], 0
    for v in cands:
        n = len(json.dumps(_block(v["post"])))
        if not groups or len(groups[-1]) == BATCH or size + n > BATCH_BYTES:
            groups.append([])
            size = 0
        groups[-1].append(v)
        size += n
    return [{"posts": g, "prompt": "\n\n".join(f"Post {i}\n{_block(v['post'])}" for i, v in enumerate(g, 1))}
            for g in groups]


# ---------------------------------------------------------------- signals
def _sid(p):
    """The status id of a post, so that x.com and twitter.com links to one post count as one."""
    m = re.search(r"/status(?:es)?/(\d+)", p.get("url") or "")
    return m.group(1) if m else p.get("url")


def _keys(s):
    return {k for k in [_key(s.get("project"))] + [_key(a) for a in s.get("aliases") or []] if k}


def _span(s):
    """(first, last) times of the posts of signal s. A post without a status link has the signal's date."""
    times = [_p(post_time(p) or s["date"]) for p in s["posts"]] or [_p(s["date"])]
    return min(times), max(times)


def _usable(s):
    """An automatic signal from the state file that the build can work with."""
    try:
        return (isinstance(s, dict) and s.get("auto") is True
                and all(isinstance(s.get(k), str) and s[k] for k in ("project", "subject", "claim", "category"))
                and isinstance(s.get("aliases"), list) and all(isinstance(a, str) for a in s["aliases"])
                and isinstance(s.get("posts"), list) and bool(s["posts"])
                and all(isinstance(p, dict) and all(isinstance(p.get(k), str) for k in ("url", "role", "stance", "evidence", "note"))
                        for p in s["posts"])
                and bool(_span(s)))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return False


def _signal(f, post):
    return {"project": f["project"], "subject": f["subject"], "aliases": f["aliases"], "category": f["category"],
            "claim": f["claim"], "amount_usd_claimed": f["amount_usd_claimed"], "posts": [post], "postmortem": None,
            "outcome": None, "links": [], "auto": True}


def _fold(curated, auto):
    """{id(automatic signal): the curated signal it belongs to, or None}. It belongs to the newest curated signal that
    names its project and whose posts are no more than 90 days away from its own posts."""
    gap = dt.timedelta(days=EXPIRE_DAYS)
    cur = sorted(((c, _keys(c), _span(c)) for c in curated), key=lambda x: x[2][1], reverse=True)
    owner = {}
    for a in auto:
        key, (first, last) = _key(a["project"]), _span(a)
        owner[id(a)] = next((c for c, keys, (cf, cl) in cur if key in keys and first <= cl + gap and last >= cf - gap), None)
    return owner


def _targets(curated, auto, owner):
    """The signals that a new post can join, in order of preference: curated signals, newest first, then automatic
    ones, newest first. holder is the automatic signal that takes the post; a curated signal has none until the build
    first adds a post to it."""
    held = {}
    for a in auto:
        if owner[id(a)] is not None: held.setdefault(id(owner[id(a)]), []).append(a)
    cur, own = [], []
    for c in curated:
        mine = held.get(id(c), [])
        spans = [_span(s) for s in [c, *mine]]
        cur.append({"keys": _keys(c), "first": min(s[0] for s in spans), "last": max(s[1] for s in spans), "curated": c,
                    "holder": mine[0] if mine else None, "seen": {_sid(p) for s in [c, *mine] for p in s["posts"]}})
    for a in auto:
        if owner[id(a)] is None:
            first, last = _span(a)
            own.append({"keys": _keys(a), "first": first, "last": last, "curated": None, "holder": a,
                        "seen": {_sid(p) for p in a["posts"]}})
    return sorted(cur, key=lambda g: g["last"], reverse=True) + sorted(own, key=lambda g: g["last"], reverse=True)


def _place(f, p, targets):
    """Add a post about an incident to its signal. Returns (the signal it joined, a new automatic signal or None)."""
    gap, t, key = dt.timedelta(days=EXPIRE_DAYS), _p(p["created_at"]), _key(f["project"])
    post = {"url": p["url"], "role": p["role"], "stance": f["stance"], "evidence": f["evidence"], "note": f["note"]}
    g = next((g for g in targets if key in g["keys"] and g["first"] - gap <= t <= g["last"] + gap), None)
    if g is None:
        s = _signal(f, post)
        targets.append({"keys": _keys(s), "first": t, "last": t, "curated": None, "holder": s, "seen": {_sid(post)}})
        return s, s
    if _sid(post) in g["seen"]:
        return g["holder"] or g["curated"], None
    g["seen"].add(_sid(post))
    g["first"], g["last"] = min(g["first"], t), max(g["last"], t)
    if g["holder"] is None:  # the first post that the build adds to a curated signal
        g["holder"] = _signal(dict(f, project=g["curated"]["project"], aliases=[]), post)
        return g["holder"], g["holder"]
    s = g["holder"]
    s["posts"].append(post)
    if g["curated"] is None:
        for name in [f["project"]] + f["aliases"]:
            if len(s["aliases"]) < MAX_ALIASES and (k := _key(name)) and k not in g["keys"]:
                g["keys"].add(k)
                s["aliases"].append(name)
    if s["amount_usd_claimed"] is None:
        s["amount_usd_claimed"] = f["amount_usd_claimed"]
    return s, None


def _apply(results, targets, cache, stamp):
    """Remember each answer in cache and add the posts about incidents to their signals. A failed question counts
    against its posts, so they wait behind new posts next time. Returns (new automatic signals, posts about incidents)."""
    new, found = [], 0
    for c, answer, error in results:
        if error:
            for v in c["posts"]: v["fails"] += 1
        if answer is None: continue  # failed or not asked: ask again next build
        items = answer.get("posts") if isinstance(answer.get("posts"), list) else []
        by_n = {}
        for i, item in enumerate(items, 1):
            if isinstance(item, dict):
                n = item.get("n")
                by_n.setdefault(n if isinstance(n, int) and not isinstance(n, bool) else i, item)
        for n, v in enumerate(c["posts"], 1):
            p, item = v["post"], by_n.get(n)
            why = _clean(item["reason"], 160) if isinstance(item, dict) and isinstance(item.get("reason"), str) else ""
            f = parse(item, p)
            if f is None:
                cache[p["id"]] = {"t": stamp, "signal": None,
                                  "why": why if isinstance(item, dict) and item.get("incident") is False else "invalid answer"}
                continue
            s, made = _place(f, p, targets)
            if made: new.append(made)
            cache[p["id"]] = {"t": stamp, "signal": s["project"], "why": why}
            found += 1
    return new, found


def _merged(curated, auto, owner):
    """The curated signals, each with the posts that the build added to it, then the other automatic signals."""
    extra = {}
    for a in auto:
        if owner[id(a)] is not None: extra.setdefault(id(owner[id(a)]), []).extend(a["posts"])
    out = []
    for c in curated:
        if id(c) in extra:
            seen, posts = {_sid(p) for p in c["posts"]}, list(c["posts"])
            for p in extra[id(c)]:
                if _sid(p) not in seen:
                    seen.add(_sid(p))
                    posts.append(p)
            c = dict(c, posts=posts)
        out.append(c)
    return out + [dict(a, posts=list(a["posts"])) for a in auto if owner[id(a)] is None]


def signals(curated, posts, now, errors, auto_path=AUTO, cache_path=CACHE, env=None):
    """The signals of x_signals.json (curated) and the automatic ones, after checking the new posts from xfetch.py:
    the list that xscore.score_signals takes. A curated signal that the build found posts about is a copy with those
    posts added; the input is not changed."""
    env = os.environ if env is None else env
    try:
        raw = _read(auto_path, {})
        stored = raw.get("signals") if isinstance(raw, dict) and isinstance(raw.get("signals"), list) else []
        horizon = now - dt.timedelta(days=EXPIRE_DAYS)
        auto = [s for s in stored if _usable(s) and _span(s)[1] >= horizon]
    except Exception as e:
        errors.append(f"xcurate: {type(e).__name__}: {e}"[:200])
        return curated
    try:
        t0, stamp, before = time.time(), _iso(now), json.dumps(stored, sort_keys=True)
        raw = _read(cache_path, {})
        raw = raw if isinstance(raw, dict) else {}
        cache = {k: v for k, v in raw.items() if isinstance(v, dict) and _fresh(v.get("t"), now)}
        cands = candidates(posts, cache, now, stamp)
        batches = _batches(cands)
        url, token = env.get("CYBER_AI_URL"), env.get("CYBER_AI_TOKEN")
        results = ask(batches[:MAX_QUESTIONS], url, token, system=SYSTEM, schema=SCHEMA, max_tokens=MAX_TOKENS,
                      budget=BUDGET) if batches and url and token else []
        if batches and not (url and token):
            errors.append(f"xcurate: CYBER_AI_URL and CYBER_AI_TOKEN are not set; {len(cands)} X posts not checked")
        new, found = _apply(results, _targets(curated, auto, _fold(curated, auto)), cache, stamp)
        auto = sorted(auto + new, key=lambda s: _span(s)[1], reverse=True)
        failures = [e for _, _, e in results if e]
        left = sum("post" in v for v in cache.values())
        if results and (failures or left):
            errors.append(f"xcurate: {len(failures)} of {len(results)} questions failed, {left} X posts left for the next build"
                          + (f" ({failures[-1]})" if failures else ""))
        if json.dumps(auto, sort_keys=True) != before:
            _write(auto_path, {"updated": stamp, "signals": auto}, indent=1)
        if cands or len(cache) != len(raw):
            _write(cache_path, cache, separators=(",", ":"))
        print(f"xcurate: {len(cands)} posts to check, {sum(len(c['posts']) for c, a, _ in results if a is not None)} answered, "
              f"{found} about incidents, {len(new)} signals started, {len(auto)} automatic signals, {time.time() - t0:.0f}s",
              flush=True)
    except Exception as e:
        errors.append(f"xcurate: {type(e).__name__}: {e}"[:200])
    return _merged(curated, auto, _fold(curated, auto))
