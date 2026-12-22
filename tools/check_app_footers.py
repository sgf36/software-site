"""Check every app site's footer links to every other app.

    py tools/check_app_footers.py            # all pages in each site's sitemap
    py tools/check_app_footers.py --quick    # home page of each site only

The app list is read from the LIVE https://software.spencerfields.com/apps-footer.php,
the same file the footers load, so this cannot drift from what visitors see.
For each page it checks:
  1. the page loads apps-footer.php;
  2. it has a <ul data-sf-apps> list;
  3. that list's fallback links (what shows if the script fails) name every
     other app.
Exit code 1 if any page fails. Read-only: it only sends GET requests.
"""
import json
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import requests

REGISTRY_URL = "https://software.spencerfields.com/apps-footer.php"
UA = {"User-Agent": "sf-footer-check/1.0"}
S = requests.Session()
S.headers.update(UA)


def registry():
    js = S.get(REGISTRY_URL, timeout=30).text
    m = re.search(r"/\* SF-APPS-REGISTRY \*/ var REG = (\{.*?\}); /\* /SF-APPS-REGISTRY \*/", js, re.S)
    if not m:
        sys.exit(f"could not read the app list from {REGISTRY_URL}")
    return json.loads(m.group(1))["apps"]


def host(url):
    return re.match(r"https?://([^/]+)", url).group(1)


def pages(site, quick):
    if quick:
        return [site]
    try:
        root = ET.fromstring(S.get(site + "sitemap.xml", timeout=30).content)
        locs = [e.text.strip() for e in root.iter() if e.tag.endswith("loc") and e.text]
        return [u for u in locs if host(u) == host(site)] or [site]
    except Exception:  # noqa: BLE001
        return [site]


def check(url, others):
    try:
        r = S.get(url, timeout=30)
    except Exception as e:  # noqa: BLE001
        return url, [f"fetch failed: {e}"]
    if r.status_code != 200:
        return url, [f"HTTP {r.status_code}"]
    html = r.text
    problems = []
    if "software.spencerfields.com/apps-footer.php" not in html:
        problems.append("does not load apps-footer.php")
    m = re.search(r"<ul[^>]*\bdata-sf-apps\b[^>]*>(.*?)</ul>", html, re.S)
    if not m:
        problems.append("no <ul data-sf-apps> list in the footer")
    else:
        fallback = m.group(1)
        missing = [a["name"] for a in others if host(a["url"]) not in fallback]
        if missing:
            problems.append("fallback list missing: " + ", ".join(missing))
    return url, problems


def main():
    quick = "--quick" in sys.argv
    apps = registry()
    jobs = []
    for app in apps:
        others = [a for a in apps if a is not app]
        for url in pages(app["url"], quick):
            jobs.append((url, others))
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda j: check(*j), jobs))
    bad = [(u, p) for u, p in results if p]
    for u, p in bad:
        print(f"FAIL {u}\n     " + "\n     ".join(p))
    print(f"{len(results)} pages on {len(apps)} sites checked, {len(bad)} failing")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
