"""Compare every file live on each spencerfields.com site with its GitHub repo.

    py tools/site_drift_audit.py                 # every site
    py tools/site_drift_audit.py wren dawnlist   # named sites only
    py tools/site_drift_audit.py --json out.json

Read-only. It lists each docroot through the cPanel API (token from Windows
Credential Manager, service cpanel-easypost-site, account spencgh6), fetches
every file, and compares it with the same path at origin/<branch> after a
`git fetch`. Line endings are ignored for text files.

For each file that differs, or is only live, it looks the live content up in
the repo's whole history, which is the "why":
  live = older commit   the live file is a version the repo has since moved on from
                        (the repo is ahead; a deploy is outstanding)
  live = newer commit   the live file is in history but not on the branch audited
                        (deployed from another branch)
  never committed       nobody committed what is live (edited on the server or
                        deployed from uncommitted work)
Sites with no repo are compared with their local source folder instead.
"""
import hashlib
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import keyring
import requests

HOST = "https://box5192.bluehost.com:2083"
USER = "spencgh6"
HOME = f"/home2/{USER}"
OD = Path(r"C:/Users/SpencerFields/OneDrive - Spencer Fields/Apps/Claude")
U = Path(r"C:/Users/SpencerFields")

SITES = {
    "ivemoved": dict(docroot="ivemoved.spencerfields.com", repo=U / "ive-moved", sub="site", branch="main"),
    "wren": dict(docroot="wren.spencerfields.com", repo=OD / "wren", sub="web", branch="main"),
    "easy-post": dict(docroot="easy-post.spencerfields.com", repo=OD / "EasyPost-Desktop-App", sub="site", branch="main"),
    "dawnlist": dict(docroot="dawnlist.spencerfields.com", repo=U / "dawnlist-site", sub="", branch="main"),
    "software": dict(docroot="software.spencerfields.com", repo=OD / "sites/software-site", sub="", branch="main",
                     # go/ (click counter) and shop-stats/ come from the Etsy dashboard repo.
                     extra=[("go/", OD / "etsy/dashboard", "web/go/", "main"),
                            ("shop-stats/", OD / "etsy/dashboard", "web/", "main")]),
    "dmarc": dict(docroot="dmarc.spencerfields.com", local=OD / "tenant-security/dmarc-dashboard/web"),
    "aptitude": dict(docroot="aptitude-advanced-practice.spencerfields.com", local=OD / "job-search/assessment-prep/site/public"),
    "impressiveoutreach": dict(docroot="impressiveoutreach.spencerfields.com", local=U / "impressiveoutreach-site/web"),
}
TEXT = {".html", ".htm", ".css", ".js", ".json", ".php", ".txt", ".xml", ".svg", ".md", ".webmanifest", ".htaccess", ".csv", ".ini"}
# Repo files that are tooling, never served.
NOT_SERVED = re.compile(r"^shop-stats/go/|^_src/|(^|/)(_[^/]*|deploy[^/]*\.py|README[^/]*|HANDOFF[^/]*|tools/.*|tests?/.*|.*\.sha256|.*\.pyc|__pycache__/.*|\.git.*|.*\.py|.*\.ps1|.*\.patch)$")
# Live files that are server state, not source.
SERVER_STATE = re.compile(r"(^|/)(\.well-known/.*|cgi-bin/.*|error_log|.*\.cache.*|cache/.*|data/.*|logs?/.*|\.user\.ini|php\.ini|.*-cache\.json|ig-media/.*|pin-media/.*|contact-strings\.php|\.htaccess)$")

S = requests.Session()
S.headers["Authorization"] = f"cpanel {USER}:{keyring.get_password('cpanel-easypost-site', USER)}"
S.headers["User-Agent"] = "sf-drift-audit/1.0"
# Public fetches never carry the cPanel token.
W = requests.Session()
W.headers["User-Agent"] = "sf-drift-audit/1.0"


def api(module, func, **params):
    for _ in range(4):
        try:
            r = S.get(f"{HOST}/execute/{module}/{func}", params=params, timeout=90)
            j = r.json()
            if j.get("status") == 1:
                return j.get("data")
            raise RuntimeError(f"{module}/{func} {params.get('dir', params.get('file', ''))}: {j.get('errors')}")
        except (requests.RequestException, ValueError):
            continue
    raise RuntimeError(f"{module}/{func} failed repeatedly")


def live_files(root):
    out, todo = {}, [""]
    while todo:
        rel = todo.pop()
        for e in api("Fileman", "list_files", dir=f"{root}/{rel}".rstrip("/"), show_hidden=1) or []:
            p = f"{rel}/{e['file']}".lstrip("/")
            if e.get("type") == "dir":
                todo.append(p)
            elif e.get("type") == "file":
                out[p] = int(e.get("mtime") or 0)
    return out


def live_bytes(root, rel):
    """What the server holds. Served files come over HTTPS: the cPanel
    get_file_content call was seen returning reshuffled whitespace for files
    that HTTPS showed byte-identical to the repo. PHP (executed, not served)
    and anything HTTPS refuses fall back to the API."""
    host = root.rsplit("/", 1)[1]
    if not rel.endswith((".php", ".htaccess", ".ini")) and not rel.startswith("."):
        r = W.get(f"https://{host}/{rel}", timeout=120)
        if r.status_code == 200:
            return r.content
    try:
        d = api("Fileman", "get_file_content", dir=f"{root}/{Path(rel).parent.as_posix()}".rstrip("/."), file=Path(rel).name)
        return (d or {}).get("content", "").encode("utf-8", "surrogateescape")
    except RuntimeError:
        return b""


def api_norm(b):
    """cPanel's get_file_content treats HTML-looking files as editor input: it
    moves whitespace and inserts or merges <meta charset> tags. Compare what
    is left once both are removed."""
    b = re.sub(rb'<meta charset="?utf-8"?\s*/?>', b"", b, flags=re.I)
    return re.sub(rb"\s+", b"", b)


def norm(rel, b):
    if Path(rel).suffix.lower() in TEXT or rel.endswith(".htaccess"):
        return b.replace(b"\r\n", b"\n").rstrip(b"\n")
    return b


def git(repo, *a, inp=None):
    return subprocess.run(["git", "-C", str(repo), *a], input=inp, capture_output=True, check=False).stdout


def blob_id(b):
    return hashlib.sha1(b"blob %d\0" % len(b) + b).hexdigest()


def audit(name, cfg):
    root = f"{HOME}/{cfg['docroot']}"
    live = live_files(root)
    if "repo" in cfg:
        repo, sub, ref = cfg["repo"], cfg["sub"], f"origin/{cfg['branch']}"
        git(repo, "fetch", "-q", "origin")
        head = git(repo, "log", "-1", "--format=%h %cs %s", ref).decode().strip()
        names = git(repo, "ls-tree", "-r", "--name-only", ref, "--", sub or ".").decode().splitlines()
        cut = len(sub) + 1 if sub else 0
        src = {n[cut:]: n for n in names}
        src = {k: (repo, ref, v) for k, v in src.items()}
        for prefix, xrepo, xsub, xbranch in cfg.get("extra", []):
            git(xrepo, "fetch", "-q", "origin")
            for n in git(xrepo, "ls-tree", "-r", "--name-only", f"origin/{xbranch}", "--", xsub).decode().splitlines():
                src[prefix + n[len(xsub):]] = (xrepo, f"origin/{xbranch}", n)
        read_src = lambda rel: git(src[rel][0], "show", f"{src[rel][1]}:{src[rel][2]}")
    else:
        repo, ref, head = None, None, "no repo: compared with " + str(cfg["local"])
        base = cfg["local"]
        src = {p.relative_to(base).as_posix(): p for p in base.rglob("*") if p.is_file()} if base.exists() else {}
        read_src = lambda rel: src[rel].read_bytes()

    rows = {"same": [], "differ": [], "live_only": [], "repo_only": [], "server_state": []}

    def one(rel):
        if SERVER_STATE.search(rel):
            return "server_state", rel, ""
        if rel not in src:
            why = ""
            if repo:
                why = history(repo, ref, rel, live_bytes(root, rel))
            return "live_only", rel, why
        try:
            lb = live_bytes(root, rel)
        except Exception as e:  # noqa: BLE001
            return "differ", rel, f"could not read live: {e}"
        sb = read_src(rel)
        if norm(rel, lb) == norm(rel, sb):
            return "same", rel, ""
        if rel.endswith((".php", ".htaccess", ".ini")) and api_norm(lb) == api_norm(sb):
            return "same", rel, ""  # read through the API, which rewrites <head> (see api_norm)
        return "differ", rel, history(repo, ref, rel, lb) if repo else "differs from local source"

    with ThreadPoolExecutor(8) as ex:
        for kind, rel, why in ex.map(one, sorted(live)):
            rows[kind].append((rel, why))
    for rel in sorted(set(src) - set(live)):
        if not NOT_SERVED.search(rel):
            rows["repo_only"].append((rel, ""))
    return dict(site=name, docroot=cfg["docroot"], repo_head=head, counts={k: len(v) for k, v in rows.items()}, rows=rows)


def history(repo, ref, rel, live):
    """Where, if anywhere, the live content sits in the repo's history."""
    for variant in {live, live.replace(b"\r\n", b"\n"), live.replace(b"\n", b"\r\n").replace(b"\r\r\n", b"\r\n")}:
        bid = blob_id(variant)
        if subprocess.run(["git", "-C", str(repo), "cat-file", "-e", bid], capture_output=True).returncode == 0:
            c = git(repo, "log", "--all", "-1", "--format=%h %cs", f"--find-object={bid}").decode().strip()
            on_branch = git(repo, "log", ref, "-1", "--format=%h", f"--find-object={bid}").decode().strip()
            return f"live = {'older' if on_branch else 'other-branch'} commit {c}"
    return "never committed"


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    jpath = sys.argv[sys.argv.index("--json") + 1] if "--json" in sys.argv else None
    if jpath in args:
        args.remove(jpath)
    results = []
    for name, cfg in SITES.items():
        if args and name not in args:
            continue
        r = audit(name, cfg)
        results.append(r)
        c = r["counts"]
        print(f"\n== {name}  ({r['docroot']})  repo {r['repo_head']}")
        print(f"   same {c['same']}  differ {c['differ']}  live-only {c['live_only']}  repo-only {c['repo_only']}  server-state {c['server_state']}")
        for kind in ("differ", "live_only", "repo_only"):
            groups = {}
            for rel, why in r["rows"][kind]:
                groups.setdefault(why or "-", []).append(rel)
            for why, rels in groups.items():
                print(f"   {kind:9} {len(rels):4}  {why}: {', '.join(rels[:6])}{' ...' if len(rels) > 6 else ''}")
    if jpath:
        Path(jpath).write_text(json.dumps(results, indent=1), encoding="utf-8")
    return 1 if any(r["counts"]["differ"] or r["counts"]["live_only"] or r["counts"]["repo_only"] for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
