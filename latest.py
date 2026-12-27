"""Find the newest upstream version of a package, asking the place nixpkgs gets its source from.

`source` says whom to ask, the `ask_*` functions ask, and `pick` reads the answer for one package.
Answers are kept per upstream project, because many packages can share one.
"""

import collections
import gzip
import io
import itertools
import json
import re
import subprocess
import tarfile
import urllib.error
import urllib.parse
import urllib.request

AGENT = "nixbump (+https://github.com/caverav/nixbump)"
GITLABS = {"gitlab.com", "gitlab.freedesktop.org", "gitlab.gnome.org", "invent.kde.org", "salsa.debian.org", "framagit.org"}
GITEAS = {"codeberg.org", "gitea.com"}
SNAPSHOT = re.compile(r"(.*unstable-)(\d{4}-\d\d-\d\d)")
UNFINISHED = re.compile(r"(?<![a-z])(alpha|beta|rc|dev|pre|preview|nightly|snapshot|canary|test|testing|eap|insiders?|next|eom|eol)(?![a-z])|\d(a|b|rc)\d", re.I)


def version_key(version):
    """Sort key with the same order as Nix's builtins.compareVersions."""
    special = {"pre": (0, 0), "": (1, 0)}
    return [
        # Nix parses numbers as 32-bit ints; longer ones compare as text
        special.get(c) or ((3, int(c)) if c[0] in "0123456789" and int(c) < 2**31 else (2, c))
        for c in re.findall(r"[0-9]+|[^0-9.\-]+", version)
    ]


def newer(a, b):
    """True if version a is newer than version b."""
    pairs = itertools.zip_longest(version_key(a), version_key(b), fillvalue=(1, 0))
    return next((x > y for x, y in pairs if x != y), False)


# Generated sets: nixpkgs updates each as a whole, and one public file lists every version in it.
SETS = {
    "rPackages": "cran", "haskellPackages": "hackage", "typstPackages": "typst", "emacsPackages": "emacs",
    "perlPackages": "cpan", "perl5Packages": "cpan", "sbclPackages": "quicklisp", "texlivePackages": None,
    "gnomeExtensions": None, "akkuPackages": None, "linuxKernel": None, "androidenv": None, "vimPlugins": None,
    "chickenPackages_5": None, "chickenPackages_6": None,
}


def from_index(attr, version, src):
    """(index, project) if one of the public indexes should list this package."""
    prefix, _, name = attr.replace('"', "").partition(".")
    site, url = SETS.get(prefix), src[0] or ""
    if m := re.match(r"mirror://(hackage|cpan)/(?:.*/)?([^/]+?)-v?\d[^/-]*\.(?:tar\.\w+|tgz|zip)$", url):
        return m[1], m[2]
    if site == "typst":
        return site, re.sub(r"_\d+(_\d+)*$", "", name)
    if site == "quicklisp":
        m = re.match(r"https?://beta\.quicklisp\.org/archive/([^/]+)/", url)
        return m and (site, m[1])
    if site in ("cran", "emacs"):
        return site, name
    return None


def source(attr, src):
    """Return (site, project, tag) for a source [url, tag, rev]. The tag is None if the site lists plain versions."""
    url, tag, rev = src
    url = url or ""
    if attr.startswith("rubyPackages"):
        return "gem", attr.partition(".")[2], None
    if m := re.match(r"https?://(?:api\.|codeload\.)?github\.com/(?:repos/)?([^/]+)/([^/]+)/(.*)", url):
        path = m[3]
        asset = re.match(r"releases/download/([^/]+)/", path) or re.match(r"archive/(?:refs/tags/)?(.+?)\.(?:tar\.\w+|tgz|zip)$", path)
        tag = tag or (rev or "").removeprefix("refs/tags/") or (asset and urllib.parse.unquote(asset[1]))
        return "github", f"{m[1]}/{re.sub(r'[.]git$', '', m[2])}".lower(), tag
    if m := re.match(r"mirror://pypi/./([^/]+)/", url) or re.match(r"https://files\.pythonhosted\.org/packages/source/./([^/]+)/", url):
        return "pypi", m[1].lower().replace("_", "-"), None
    if m := re.match(r"https://(?:static\.)?crates\.io/(?:api/v1/)?crates/([^/]+)/", url):
        return "crates", m[1], None
    if m := re.match(r"https://registry\.npmjs\.org/((?:@[^/]+/)?[^/]+)/-/", url):
        return "npm", m[1], None
    if m := re.match(r"mirror://gnome/sources/([^/]+)/", url):
        return "gnome", m[1], None
    if m := re.match(r"https://([^/]+)/(?:api/v4/projects/)?(.+?)(?:/-)?/(?:repository/)?archive", url):
        project = urllib.parse.unquote(m[2])
        tag = tag or (rev or "").removeprefix("refs/tags/") or None
        if m[1] in GITLABS:
            return f"gitlab:{m[1]}", project, tag
        if m[1] in GITEAS:
            return f"gitea:{m[1]}", project, tag
    return "repology", attr, None


def template(version, tag):
    """The text around the version in a tag, and how the version is written there."""
    if not tag or re.fullmatch(r"[0-9a-f]{40}", tag):  # a commit: assume plain tags
        return "", "", "."
    for separator in (".", "_", "-"):
        written = version.replace(".", separator)
        if written and written in tag:
            before, _, after = tag.partition(written)
            return before, after, separator
    return None


def pinned(attr, numbers):
    """The version numbers a package name fixes: crystal_1_19 stays at 1.19, mariadb_114 at 11.4, hbase2 at 2."""
    for found in re.findall(r"\d+(?:_\d+)*(?=$|[-_.])", attr.rpartition(".")[2]):
        for count in range(1, len(numbers) + 1):
            if found.replace("_", "") == "".join(numbers[:count]):
                return numbers[:count]
    return None


def same(a, b):
    """0.22 and 0.22.0 are the same release."""
    return re.sub(r"([.]0)+$", "", a) == re.sub(r"([.]0)+$", "", b)


def pick(attr, version, tag, answer):
    """The newest version for this package: `version` itself if nothing is newer, None if the answer does not tell."""
    if not version:
        return None
    if snapshot := SNAPSHOT.fullmatch(version):
        head = answer.get("head")
        return head and (snapshot[1] + head if head > snapshot[2] else version)
    if "versions" in answer:  # a registry: plain versions
        groups, shape = [answer["versions"]], ("", "", ".")
    else:
        groups, shape = [answer.get("releases", []), answer.get("tags", [])], template(version, tag)
    if not shape and (release := re.fullmatch(r"(.+)-(\d+)", version)):  # LuaRocks counts its own revisions: 3.1.0-1
        found = pick(attr, release[1], tag, answer)
        return found and (version if found == release[1] else f"{found}-1")
    if not shape:
        return None
    before, after, separator = shape
    starts = ("", "v", "V") if before in ("", "v", "V") else (before,)
    mine = re.findall(r"\d+", version) or ["0"]
    pin = pinned(attr, mine)
    best, seen = None, False
    for names in groups:
        for name in names:
            start = next((x for x in sorted(starts, key=len, reverse=True) if name.startswith(x)), None)
            if start is None or not name.endswith(after) or len(name) <= len(start) + len(after):
                continue
            found = name[len(start): len(name) - len(after)].replace(separator, ".")
            numbers = re.findall(r"\d+", found)
            if not re.match(r"\d+(?![A-Za-z])", found) and not (re.match(r"\d", found) and re.match(r"\d+[A-Za-z]", version)):
                continue
            seen = True  # the tags look as expected, so silence means there is nothing newer
            if (
                (UNFINISHED.search(found) and not UNFINISHED.search(version))
                or int(numbers[0]) >= 1900 > int(mine[0])  # a date next to normal versions
                or ("-" in found and "-" not in version)  # a rebuild or variant
                or (pin and numbers[: len(pin)] != pin)
            ):
                continue
            if best is None or newer(found, best):
                best = found
        if best and not newer(version, best):
            break  # releases are more reliable than tags, unless nixpkgs is ahead of them
    if best is None:
        return version if seen else None
    return best if newer(best, version) and not same(best, version) else version


# ---------------------------------------------------------------- questions

GITHUB = """fragment info on Repository {
  releases(first: 15, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { tagName isPrerelease isDraft } }
  refs(refPrefix: "refs/tags/", first: 40, orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) { nodes { name } }
  defaultBranchRef { target { ... on Commit { committedDate } } } }
query {"""


def ask_github(projects):
    """Ask about up to 50 repositories at once. Returns {project: answer}; an empty answer means it is gone."""
    fields = [
        f"r{i}: repository(owner: {json.dumps(p.split('/')[0])}, name: {json.dumps(p.split('/')[1])}) {{ ...info }}"
        for i, p in enumerate(projects)
    ]
    # gh fails when one repository is missing, but still prints the others
    p = subprocess.run(["gh", "api", "graphql", "-f", f"query={GITHUB}{' '.join(fields)} }}"], capture_output=True, text=True)
    data = (json.loads(p.stdout) if p.stdout.startswith("{") else {}).get("data")
    if not data and len(projects) > 1:  # too much at once for GitHub
        half = len(projects) // 2
        return {**ask_github(projects[:half]), **ask_github(projects[half:])}
    if not data:
        raise RuntimeError(f"GitHub did not answer: {(p.stderr or p.stdout)[:200]}")
    out = {}
    for i, project in enumerate(projects):
        repo = data.get(f"r{i}") or {}
        head = ((repo.get("defaultBranchRef") or {}).get("target") or {}).get("committedDate")
        out[project] = repo and {
            "releases": [r["tagName"] for r in repo["releases"]["nodes"] if not r["isPrerelease"] and not r["isDraft"]],
            "tags": [r["name"] for r in (repo["refs"] or {"nodes": []})["nodes"]],
            "head": head and head[:10],
        }
    return out


def fetch(url, limit=60, packed=False):
    headers = {"User-Agent": AGENT, **({"Accept-Encoding": "gzip"} if packed else {})}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=limit) as response:
        body = response.read()
        return gzip.decompress(body) if packed and response.headers.get("Content-Encoding") == "gzip" else body


def repology_newest(packages):
    return sorted({p["version"] for p in packages if p["status"] in ("newest", "unique")})


def repology_page(start):
    """200 projects of Repology's list of nixpkgs: ({attribute: answer}, where to go on, "" at the end)."""
    page = json.loads(fetch(
        f"https://repology.org/api/v1/projects/{urllib.parse.quote(start + '/', safe=':/') if start else ''}?inrepo=nix_unstable", limit=120, packed=True
    ))
    out = {}
    for packages in page.values():
        for p in packages:
            if p["repo"] == "nix_unstable" and p.get("srcname"):
                own = [p["version"]] if p["status"] in ("devel", "rolling") else []
                out[p["srcname"]] = {"versions": repology_newest(packages) + own}
    last = max(page, default=start)
    if last == start:
        return out, ""
    # sets with an index of their own; ";" sorts right after ":"
    skip = next((s for s in ("emacs:", "haskell:", "lisp:", "perl:", "r:") if last.startswith(s)), None)
    return out, skip[:-1] + ";" if skip else last


def index(site):
    """Download one public index: {project: answer}."""
    out = collections.defaultdict(set)
    if site == "cran":
        bioc = "https://bioconductor.org/packages/release/"
        for base in ("https://cran.r-project.org/", *(bioc + d for d in ("bioc/", "data/annotation/", "data/experiment/", "workflows/"))):
            text = gzip.decompress(fetch(f"{base}src/contrib/PACKAGES.gz", limit=300)).decode()
            for name, version in re.findall(r"^Package: (\S+)\n(?:.+\n)*?Version: (\S+)", text, re.M):
                out[re.sub(r"[.]", "_", name)].add(version)
    elif site == "hackage":
        packed = io.BytesIO(fetch("https://hackage.haskell.org/00-index.tar.gz", limit=600))
        with tarfile.open(fileobj=packed, mode="r|gz") as tar:
            for entry in tar:
                parts = entry.name.removeprefix("./").split("/")
                if len(parts) == 3 and parts[2].endswith(".cabal"):
                    out[parts[0]].add(parts[1])
    elif site == "typst":
        for p in json.loads(fetch("https://packages.typst.org/preview/index.json", limit=300)):
            out[p["name"]].add(p["version"])
    elif site == "cpan":
        text = gzip.decompress(fetch("https://www.cpan.org/modules/02packages.details.txt.gz", limit=300)).decode()
        for name, version in re.findall(r"/([^/\s]+?)-v?(\d[^/\s-]*)\.(?:tar\.\w+|tgz|zip)$", text, re.M):
            out[name].add(version)
    elif site == "emacs":
        for host in ("melpa.org", "stable.melpa.org"):
            for name, p in json.loads(fetch(f"https://{host}/archive.json", limit=300)).items():
                out[name].add(".".join(map(str, p["ver"])))
        for url in ("https://elpa.gnu.org/packages/", "https://elpa.nongnu.org/nongnu/"):
            text = fetch(f"{url}archive-contents", limit=300).decode()
            for name, version in re.findall(r"^\s*\((\S+)\s+\.\s+\[\(([\d ]+)\)", text, re.M):
                out[name].add(version.replace(" ", "."))
    elif site == "quicklisp":
        dist = fetch("https://beta.quicklisp.org/dist/quicklisp.txt").decode()
        releases = re.search(r"^release-index-url: (\S+)", dist, re.M)[1].replace("http:", "https:")
        for name, version in re.findall(r"^(\S+) \S+/\1-([^/\s]+)\.tgz ", fetch(releases, limit=300).decode(), re.M):
            out[name].add(version)
    if len(out) < 100:
        raise ValueError(f"the {site} index looks incomplete")
    return {name: {"versions": sorted(versions)} for name, versions in out.items()}


def ask(site, project):
    """Ask any other site about one project. An empty answer means the site does not know it."""
    name, _, host = site.partition(":")
    quoted = urllib.parse.quote(project, safe="@" if name == "npm" else "")
    try:
        if name == "pypi":
            return {"versions": [json.loads(fetch(f"https://pypi.org/pypi/{quoted}/json"))["info"]["version"]]}
        if name == "gem":
            return {"versions": [json.loads(fetch(f"https://rubygems.org/api/v1/versions/{quoted}/latest.json"))["version"]]}
        if name == "npm":
            return {"versions": [json.loads(fetch(f"https://registry.npmjs.org/{quoted}/latest"))["version"]]}
        if name == "crates":
            crate = json.loads(fetch(f"https://crates.io/api/v1/crates/{quoted}"))["crate"]
            return {"versions": [crate["max_stable_version"] or crate["max_version"]]}
        if name == "gnome":
            # odd minor versions were development releases until GNOME 40
            versions = json.loads(fetch(f"https://download.gnome.org/sources/{quoted}/cache.json"))[2][project]
            return {"versions": [v for v in versions if int(v.split(".")[0]) >= 40 or int((v.split(".") + ["0"])[1]) % 2 == 0]}
        if name == "gitlab":
            tags = json.loads(fetch(f"https://{host}/api/v4/projects/{quoted}/repository/tags?per_page=40"))
            head = json.loads(fetch(f"https://{host}/api/v4/projects/{quoted}/repository/commits?per_page=1"))
            return {"tags": [t["name"] for t in tags], "head": head and head[0]["committed_date"][:10]}
        if name == "gitea":
            tags = json.loads(fetch(f"https://{host}/api/v1/repos/{project}/tags?limit=40"))
            head = json.loads(fetch(f"https://{host}/api/v1/repos/{project}/commits?limit=1&stat=false&files=false"))
            return {"tags": [t["name"] for t in tags], "head": head and head[0]["created"][:10]}
        if name == "repology":
            found = json.loads(fetch(
                "https://repology.org/tools/project-by?repo=nix_unstable&name_type=srcname"
                f"&target_page=api_v1_project&name={quoted}"
            ))
            return {"versions": repology_newest(found)}
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403, 404, 410):
            return {}
        raise
    except (KeyError, IndexError, TypeError, ValueError):
        return {}
    raise ValueError(site)
