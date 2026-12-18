"""Project and local title-based grouping for Ardia tabs (Python 3.9+)."""

import json
import math
import re
import subprocess
from collections import Counter
from operator import mul
from pathlib import Path
from urllib.parse import urlsplit


_HELPER = Path(__file__).resolve().with_name("ardia-topics")
_GITHUB_ROUTES = set("orgs users settings topics collections events marketplace notifications search features sponsors explore".split())
_STOP = set("a an and are as at be by for from how in is it of on or the this to with your guide tutorial docs documentation".split())
_SITE_SUFFIX = re.compile(
    r"\s+[-–—|·]\s+(?:YouTube|GitHub|Stack Overflow|Google Search|Wikipedia|Reddit)$", re.I
)


def _project(url):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").removeprefix("www.")
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not re.fullmatch(r"[\w.:-]+", host):
        return None
    if host in ("localhost", "127.0.0.1", "::1"):
        if port is None:
            port = 443 if parts.scheme == "https" else 80
        return f"localhost:{port}"
    if host == "ardia.dev" or host.endswith(".ardia.dev"):
        return "Ardia"
    if host == "docs.github.com":
        return "GitHub Docs"

    # The same repository can appear as a web page, raw file or API endpoint.
    if host in ("github.com", "raw.githubusercontent.com", "api.github.com"):
        path = parts.path.lower().strip("/")
        if host == "api.github.com":
            if not path.startswith("repos/"):
                return host
            path = path[6:]
        match = re.match(r"([a-z0-9-]+)/([a-z0-9_.-]+)(?:/|$)", path)
        if match and match[1] not in _GITHUB_ROUTES:
            owner, repo = match[1], match[2].removesuffix(".git")
            if owner == "ardia-browser" and repo in ("ardia", "plugins", "ardia-plugins"):
                return "Ardia"
            if (owner, repo) == ("github", "docs"):
                return "GitHub Docs"
            if repo not in ("", ".", ".."):
                return f"{owner}/{repo}"
    return host


def _embeddings(titles):
    # One fixed executable, one JSON batch. Titles never enter a command line.
    try:
        result = subprocess.run(
            [str(_HELPER)], input=json.dumps(titles).encode(), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=True, timeout=5,
        )
        vectors = json.loads(result.stdout)
        if isinstance(vectors, list) and len(vectors) == len(titles):
            return vectors
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return [None] * len(titles)


def _tfidf(words):
    """Unit-length sparse vectors with binary term frequency for short titles."""
    df = Counter(term for row in words for term in row)
    idf = {t: 1 + math.log((len(words) + 1) / (n + 1)) for t, n in df.items()}
    vectors = []
    for row in words:
        norm = math.sqrt(sum(idf[t] ** 2 for t in row))
        vectors.append({t: idf[t] / norm for t in row})
    return vectors


def _label(words, members):
    first = words[members[0]]
    counts = Counter(t for i in members for t in words[i])
    common = [t for t, n in counts.most_common(3) if n > 1]
    # A semantic match need not share any vocabulary. Use the seed's keywords then.
    if not common:
        return " ".join(list(first.values())[:3])
    return " ".join(next(words[i][t] for i in members if t in words[i]) for t in common)


def _topics(tabs):
    ids, titles, words = [], [], []
    for tab_id, tab in tabs.items():
        title = _SITE_SUFFIX.sub("", " ".join((tab.get("title") or "")[:512].split()))
        if not title or title.casefold() == "new tab":
            continue
        tokens = {w.casefold(): w for w in re.findall(r"[^\W_]+(?:\+\+|#)?", title)
                  if w.casefold() not in _STOP}
        if tokens:
            ids.append(tab_id)
            titles.append(title)
            words.append(tokens)
    if len(ids) < 2:
        return

    vectors = _embeddings(titles)
    if not all(vectors):
        lexical = _tfidf(words)

    # Match the best fixed seed, not the last member: a bridge tab cannot
    # transitively join two unrelated topics. Input order breaks ties.
    clusters = {}
    for i, vector in enumerate(vectors):
        best, seed = 0.0, i
        for j in clusters:
            if vector and vectors[j]:
                score = sum(map(mul, vector, vectors[j]))
                threshold = 0.60
            else:
                score = sum(v * lexical[j].get(t, 0.0) for t, v in lexical[i].items())
                threshold = 0.34
            if score >= threshold and score > best:
                best, seed = score, j
        clusters.setdefault(seed, []).append(i)
    for members in clusters.values():
        if len(members) >= 2:
            yield _label(words, members), [ids[i] for i in members]


def groups(tabs, mode):
    """Return (label, tab IDs) pairs in first-tab order; never move singletons."""
    unique = {}
    for tab in tabs:
        if tab.get("id") not in (None, ""):
            unique.setdefault(str(tab["id"]), tab)
    if mode == "smart":
        projects = {}
        for tab_id, tab in unique.items():
            project = _project(tab.get("url") or "")
            if project:
                projects.setdefault(project, []).append(tab_id)
        pairs = projects.items()
    elif mode == "ai":
        pairs = _topics(unique)
    else:
        raise ValueError("mode must be 'smart' or 'ai'")
    return [(label[:40], ids) for label, ids in pairs if len(ids) >= 2]
