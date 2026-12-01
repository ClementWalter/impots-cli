#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click==8.3.3",
#     "websocket-client==1.9.2",
#     "beautifulsoup4==4.15.0",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""impots-cli — your impots.gouv.fr "espace particulier" from the terminal.

Lists and downloads every document of the "Documents" page (avis d'impôt,
déclarations, taxes foncières, …) and reads and writes the "messagerie
sécurisée": threads, attachments, acknowledgements of receipt, new requests.

Why a browser: the DGFiP login (cfspart-idp.impots.gouv.fr) sits behind a
Radware bot manager that answers any non-browser HTTP client with a JS
challenge page, and the messagerie is a stateful JSF/PrimeFaces app. So this
CLI attaches to a dedicated Chrome over the DevTools Protocol (CDP), runs the
document fetches inside a logged-in cfspart.impots.gouv.fr tab, and drives the
messagerie's real DOM (clicks, PrimeFaces ajax queue, file inputs).

The dedicated Chrome (profile ~/.impots-chrome, port 9224) is launched on
demand and keeps cookies and device trust between runs; `impots login` opens
it on the login page and waits for the person to sign in. On a machine with no
display (a Linux box) that Chrome runs headless and nobody can sign in there:
the session comes from the Mac instead. A login saves the DGFiP session
cookies to ~/.config/impots-cli/config.json; `impots auth-sync` pushes them to
the shared vault broker (`claudine-secret auth … impots`), the only command
that writes to the vault. A profile with no session loads them back and sets
them in Chrome over CDP before the first page load.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

import click
import websocket  # websocket-client
from bs4 import BeautifulSoup

log = logging.getLogger("impots")

ORIGIN = "https://cfspart.impots.gouv.fr"
HOME_URL = f"{ORIGIN}/enp/accueilensupres.do"
DOCS_URL = f"{ORIGIN}/enp/documents.do?n=0"
MSG_URL = f"{ORIGIN}/gaia2-zu-mapi/pages/part/portailpart.xhtml"


def env_value(name: str) -> str:
    """An env var, treating an unfilled extension setting (`${user_config.x}`) as unset."""
    value = os.environ.get(name, "").strip()
    return "" if value.startswith("${") else value


def headless_default(platform: str, environ: dict) -> bool:
    """Headless when nobody can see a window: Linux with no X11/Wayland display.

    IMPOTS_HEADLESS=1/0 forces it either way.
    """
    forced = (environ.get("IMPOTS_HEADLESS") or "").strip()
    if forced in ("0", "1"):
        return forced == "1"
    return platform.startswith("linux") and not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"))


DEFAULT_CDP = env_value("IMPOTS_CDP_URL") or "http://localhost:9224"
CONFIG_PATH = Path.home() / ".config" / "impots-cli" / "config.json"
CONNECTOR = "impots"
PROFILE_DIR = Path(env_value("IMPOTS_CHROME_PROFILE") or Path.home() / ".impots-chrome")
# The extension's Download folder setting, else ~/Downloads/impots.
DOWNLOAD_DIR = Path(env_value("IMPOTS_DOWNLOAD_DIR") or Path.home() / "Downloads" / "impots").expanduser()
CHROME_PATHS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]
# Attachment rules stated by the messagerie form itself.
ALLOWED_EXT = {".pdf", ".jpg", ".jpeg", ".tif", ".tiff", ".png", ".xls", ".xlsx", ".ods", ".odt"}
MAX_ATTACH_BYTES = 20 * 1024 * 1024
# A new demande can take a few seconds to show up in "Mes échanges".
SEND_CHECKS = 5
SEND_CHECK_DELAY = 3.0
SEND_CONFIRM_BTN = "dlgFormValider:confirmerCreationDmdBtnDlg"
NOT_LOGGED = ("Not signed in to impots.gouv.fr — run `impots connect` (the connect tool in Claude): it opens a "
              "Chrome window on the login page; sign in there, then retry.")
SHARE_FIX = "log in on the Mac with `impots login`, then run `impots auth-sync` there"
# Hosts whose cookies make up a DGFiP session (portal, messagerie, login IdP).
SESSION_URLS = [f"{ORIGIN}/", f"{ORIGIN}/enp/", f"{ORIGIN}/gaia2-zu-mapi/",
                "https://cfspart-idp.impots.gouv.fr/", "https://www.impots.gouv.fr/"]
# Bot-manager and WAF state (Radware, Imperva) belongs to the browser that earned it; it is never copied.
BOT_COOKIE_PREFIXES = ("__uzm", "incap_ses_", "visid_incap_", "nlbi_")
# Host or title of a Radware challenge or block page. Page bodies are not scanned:
# the normal login page loads Radware's own script too.
BLOCK_MARKERS = ("radware", "perfdrive", "shieldsquare", "captcha", "bot manager")

# Resolves once PrimeFaces' ajax queue is drained (the DOM is then up to date).
WAIT_JS = """(async()=>{for(let i=0;i<120;i++){await new Promise(r=>setTimeout(r,250));
 if(window.PrimeFaces && PrimeFaces.ajax.Queue.isEmpty()) return true;} return false;})()"""

# Fetches a URL in the page and returns {status, url, ct, cd, b64}.
FETCH_B64_JS = """(async()=>{
 const r = await fetch(__URL__, __OPTS__);
 const b = new Uint8Array(await r.arrayBuffer());
 let s=''; for (let i=0;i<b.length;i+=0x8000) s+=String.fromCharCode.apply(null, b.subarray(i,i+0x8000));
 return JSON.stringify({status:r.status, url:r.url, ct:r.headers.get('content-type'),
   cd:r.headers.get('content-disposition'), b64:btoa(s)});
})()"""

# Submits the messagerie form with one commandLink param, as PrimeFaces' non-ajax
# download links do, and returns the file like FETCH_B64_JS.
FORM_DOWNLOAD_JS = """(async()=>{
 const f=document.getElementById('listeDemandesForm');
 const fd=new URLSearchParams(new FormData(f)); fd.set(__ID__, __ID__);
 const r=await fetch(f.action,{method:'POST',body:fd});
 const b=new Uint8Array(await r.arrayBuffer());
 let s=''; for (let i=0;i<b.length;i+=0x8000) s+=String.fromCharCode.apply(null, b.subarray(i,i+0x8000));
 return JSON.stringify({status:r.status, url:r.url, ct:r.headers.get('content-type'),
   cd:r.headers.get('content-disposition'), b64:btoa(s)});
})()"""


# ---------------------------------------------------------------------------
# Parsing (pure functions, tested offline)
# ---------------------------------------------------------------------------

def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _iso(ddmmyyyy: str | None) -> str | None:
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", ddmmyyyy or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else None


def slugify(label: str) -> str:
    """ASCII file-system safe name (for uploads and `--ascii` names)."""
    # Typographic apostrophes and dashes separate words; NFKD would drop them.
    s = re.sub(r"[’‘`´–—]", " ", label)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")
    return s[:120] or "document"


def readable_name(label: str, description: str = "") -> str:
    """Human file name: the label, plus the property address when there is one.

    Only characters that break paths on macOS, Windows or Drive are replaced.
    """
    first = description.split(" | ", 1)[0] if description else ""
    if first and not first.lower().startswith("date limite"):
        label = f"{label} - {first}"
    s = re.sub(r"(\d{1,2}):(\d{2})", r"\1h\2", label.replace("/", "-"))
    s = re.sub(r"\s*:\s*", " - ", s)
    s = re.sub(r'[\\*?"<>|]', "", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:150] or "document"


def doc_id(token: str) -> str:
    """Short stable id for a document: the raw idEnsua token is 100+ chars."""
    return hashlib.sha1(token.encode()).hexdigest()[:10]


def parse_documents(html: str) -> list[dict]:
    """Documents of documents.do, all years, deduplicated, page order kept.

    The page renders every year twice (tabs and accordions); the year
    accordions are the `div.fr-collapse` whose id is the year. A main document
    is a link; its linked documents (accusé de réception, annexes, one avis
    per property) are GET forms carrying the `idEnsua` token.
    """
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []
    seen: set[str] = set()
    for year_div in soup.select("div.fr-collapse"):
        year = year_div.get("id") or ""
        if not re.fullmatch(r"\d{4}", year):
            continue
        names: dict[str, int] = {}
        for el in year_div.find_all(["a", "form"]):
            if el.name == "a" and "Affichage_Document_PDF?idEnsua=" in (el.get("href") or ""):
                token = el["href"].split("idEnsua=", 1)[1]
                label = _clean(el.get_text(" "))
                card = el.find_parent(class_="fr-card")
                desc_el = card.select_one(".fr-card__desc") if card else None
                linked = False
            elif el.name == "form" and el.get("action") == "Affichage_Document_PDF":
                inp = el.select_one('input[name="idEnsua"]')
                if inp is None:
                    continue
                token = inp["value"]
                card = el.find_parent(class_="fr-card")
                title = card.select_one('p[id^="titreLie"]') if card else None
                label = _clean(title.get_text(" ")) if title else ""
                desc_el = card.select_one("p.fr-text--sm") if card else None
                linked = True
            else:
                continue
            if token in seen or not label:
                continue
            seen.add(token)
            desc = _clean(desc_el.get_text(" | ")) if desc_el else ""
            base = readable_name(label, desc)
            names[base] = names.get(base, 0) + 1
            fname = base if names[base] == 1 else f"{base} ({names[base]})"
            out.append({
                "id": doc_id(token),
                "year": int(year),
                "label": label,
                "description": desc,
                "linked": linked,
                "file": f"{year}/{fname}.pdf",
                "token": token,
            })
    return out


def parse_logged_in(html: str) -> bool:
    return "j_spring_security_logout" in html


def parse_fiscal_number(html: str) -> str | None:
    """From the messagerie's (collapsed) "Mes coordonnées" panel."""
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    m = re.search(r"N°\s*fiscal\s*:\s*(\d{13})", text)
    return m.group(1) if m else None


def parse_home(html: str) -> dict:
    """Name and unread-message count from the header of any /enp/ page."""
    soup = BeautifulSoup(html, "html.parser")
    btn = soup.select_one("#btnMenuDeroulant")
    mail = soup.select_one("a.fr-btn--mail")
    m = re.search(r"(\d+)\s+nouveaux?\s+messages?", mail.get("title", "")) if mail else None
    return {"name": _clean(btn.get_text()) if btn else None,
            "unread_messages": int(m.group(1)) if m else None}


def parse_demandes(html: str) -> list[dict]:
    """Rows of the messagerie table ("Mes échanges")."""
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select('tbody[id="listeDemandesForm:listeDemandes_data"] > tr[data-rk]')
    out = []
    for tr in rows:
        cells = tr.find_all("td", recursive=False)
        if len(cells) < 7:
            continue
        # The full subject lives in a tooltip that PrimeFaces moves to <body>.
        prefix = f"listeDemandesForm:listeDemandes:{tr.get('data-ri')}:libelledemandezu:"
        tip_box = soup.find(id=lambda i, p=prefix: bool(i) and i.startswith(p))
        tip = tip_box.select_one(".ui-tooltip-text") if tip_box else None
        subject = _clean(tip.get_text() if tip else cells[1].get_text())
        classes = " ".join(tr.get("class") or [])
        out.append({
            "id": tr["data-rk"],
            "index": int(tr.get("data-ri", 0)),
            "subject": subject,
            "service": _clean(cells[2].get_text()),
            "channel": _clean(cells[3].get_text()),
            "status": _clean(cells[4].get_text()),
            "created": _iso(cells[5].get_text()),
            "last_message": _iso(cells[6].get_text()),
            "unread": "WithUnreadMsg" in classes.replace("WithOutUnreadMsg", ""),
        })
    return out


def new_demande(before: set[str], after: list[dict]) -> dict | None:
    """The demande listed in `after` but not in `before`: the proof a send went through.

    `after` is in "Mes échanges" order (latest first), so the first fresh row wins.
    """
    return next((d for d in after if d["id"] not in before), None)


def _html_to_text(el) -> str:
    for br in el.find_all("br"):
        br.replace_with("\n")
    parts = [p.get_text() for p in el.find_all("p")] if el.find("p") else [el.get_text()]
    text = "\n".join(p.rstrip() for p in parts)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_thread(html: str, demande_id: str) -> dict:
    """Messages of one expanded demande, oldest first.

    Each message is a `div.detailMessageListeDemande` panel; `...Left` panels
    come from the administration, `...Right` ones from the user.
    """
    soup = BeautifulSoup(html, "html.parser")
    row = soup.select_one(f'tr[data-rk="{demande_id}"]')
    if row is None:
        raise ValueError(f"demande {demande_id} not in page")
    exp = row.find_next_sibling("tr")
    if exp is None or "ui-expanded-row-content" not in (exp.get("class") or []):
        raise ValueError(f"demande {demande_id} is not expanded")
    messages = []
    for panel in exp.select("div.detailMessageListeDemande"):
        m = re.search(r"Msg(\d+)", panel.get("data-widget") or "")
        msg_id = m.group(1) if m else None
        head = panel.select_one(".ui-panel-titlebar")

        def field(sel, prefix=""):
            el = head.select_one(sel) if head else None
            return _clean(el.get_text(" ")).removeprefix(prefix).strip() if el else ""

        content = panel.select_one(".ui-panel-content")
        body_el = content.select_one(".formulaireVerbaimPre") if content else None
        if body_el is not None:
            body = _html_to_text(body_el)
        elif content is not None:
            for junk in content.select(".ui-confirm-dialog, [id$=':arBlock'], script, button"):
                junk.decompose()
            body = _html_to_text(content)
        else:
            body = ""
        sig = content.select_one("#signatureBlock_text") if content else None
        attachments = [
            {"name": _clean(a.get_text()), "link": a["id"]}
            for a in panel.select('a[id$=":downloadFile"]')
        ]
        ar = panel.select_one('a[id$=":getARFile"]')
        messages.append({
            "id": msg_id,
            "from": field("[id='IdStOrigineLibel']", "De :"),
            "to": field("[id='IdStDestinationLibel']", "A :"),
            "title": field("[id='IdStLibelleMsg']"),
            "date": _iso(field("[id='IdStDateCreation']")),
            "direction": "in" if "detailMessageListeDemandeLeft" in (panel.get("class") or []) else "out",
            "body": body,
            "signature": _clean(sig.get_text(" ")) if sig else "",
            "attachments": attachments,
            "receipt_link": ar["id"] if ar else None,
        })
    messages.reverse()
    closed = "Cette demande est terminée" in exp.get_text()
    return {"id": demande_id, "closed": closed, "messages": messages}


def parse_topics(html: str) -> list[dict]:
    """Subjects of the "Écrire" menu: code, label and category path."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    seen = set()
    for a in soup.select('form#menu a[onclick*="codeDemande"]'):
        m = re.search(r'name:"codeDemande",value:"(\d+)"', a["onclick"])
        mid = re.search(r'menu:menuUsager_menuid",value:"[^|"]*\|([\d_]+)"', a["onclick"])
        if not m:
            continue
        key = (m.group(1), mid.group(1) if mid else "")
        if key in seen:
            continue
        seen.add(key)
        cats = []
        for li in a.find_parents("li"):
            parent_a = li.find("a", recursive=False)
            if parent_a is not None and parent_a is not a:
                cats.append(_clean(parent_a.get_text(" ")))
        out.append({
            "code": int(m.group(1)),
            "menu_id": key[1],
            "label": _clean(a.get_text(" ")),
            "category": " > ".join(reversed([c for c in cats if c and c != "Écrire"])),
        })
    return out


def parse_recap(text: str) -> str:
    """The "Résumé de votre demande" block of the recap page, without the buttons."""
    m = re.search(r"Résumé de votre demande\s*(.*?)\s*(?:Envoyer\b|$)", text, re.S)
    body = m.group(1) if m else text
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def filename_from_cd(cd: str | None, default: str) -> str:
    if cd:
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd)
        if m:
            return urllib.parse.unquote(m.group(1))
        m = re.search(r'filename="?([^";]+)', cd)
        if m:
            return urllib.parse.unquote(m.group(1))
    return default


def safe_attachment_name(path: Path) -> str:
    """The messagerie accepts only alphanumeric file names (plus the extension)."""
    stem = unicodedata.normalize("NFKD", path.stem).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^A-Za-z0-9]", "", stem) or "document"
    return f"{stem[:60]}{path.suffix.lower()}"


def check_attachments(paths: list[Path]) -> None:
    total = 0
    for p in paths:
        if not p.is_file():
            raise click.BadParameter(f"{p}: no such file", param_hint="--attach")
        if p.suffix.lower() not in ALLOWED_EXT:
            raise click.BadParameter(
                f"{p.name}: type not accepted; allowed: {', '.join(sorted(ALLOWED_EXT))}",
                param_hint="--attach")
        total += p.stat().st_size
    if total > MAX_ATTACH_BYTES:
        raise click.BadParameter(f"attachments total {total / 1e6:.1f} MB > 20 MB limit", param_hint="--attach")


def session_cookies(raw: list[dict], now: float) -> list[dict]:
    """The DGFiP session out of a CDP cookie list: impots.gouv.fr only, live, no bot-manager state."""
    out: dict[tuple, dict] = {}
    for c in raw:
        domain = c.get("domain") or ""
        if not domain.lstrip(".").endswith("impots.gouv.fr") or c["name"].startswith(BOT_COOKIE_PREFIXES):
            continue
        expires = c.get("expires") or -1
        if 0 < expires <= now:
            continue
        cookie = {"name": c["name"], "value": c["value"], "domain": domain, "path": c.get("path") or "/",
                  "secure": bool(c.get("secure")), "httpOnly": bool(c.get("httpOnly"))}
        if c.get("sameSite") in ("Strict", "Lax", "None"):
            cookie["sameSite"] = c["sameSite"]
        if expires > 0:
            cookie["expires"] = expires
        out[(cookie["name"], domain, cookie["path"])] = cookie
    return list(out.values())


def same_session(a: list[dict], b: list[dict]) -> bool:
    """Whether two cookie lists hold the same values (order and flags ignored)."""
    def key(cookies):
        return {(c["name"], c["domain"], c["path"]): c["value"] for c in cookies}
    return key(a) == key(b)


def cdp_cookie(c: dict) -> dict:
    """A saved cookie as a Network.setCookies param.

    Host-only cookies (domain without a leading dot) are set through `url`, so
    they stay host-only instead of widening to every subdomain.
    """
    param = {k: c[k] for k in ("name", "value", "path", "secure", "httpOnly", "sameSite", "expires") if k in c}
    if c["domain"].startswith("."):
        param["domain"] = c["domain"]
    else:
        param["url"] = f"https://{c['domain']}{c.get('path') or '/'}"
    return param


def block_evidence(status: int | None, url: str, title: str) -> str | None:
    """A one-line description of a Radware challenge or block page, or None for a normal page."""
    parsed = urllib.parse.urlparse(url or "")
    haystack = f"{parsed.netloc} {title}".lower()
    if not any(m in haystack for m in BLOCK_MARKERS) and status not in (403, 429):
        return None
    return f"HTTP {status if status else '?'}, page {parsed.netloc}{parsed.path}, title «{_clean(title)[:120]}»"


def chrome_command(binary: str, port: int, profile: Path, url: str, headless: bool) -> list[str]:
    """The command line of the dedicated Chrome."""
    cmd = [binary, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
           "--no-first-run", "--no-default-browser-check"]
    if headless:
        cmd.append("--headless=new")
    return [*cmd, url]


def not_signed_in_message(blocked: str | None, had_saved: bool, headless: bool) -> str:
    """The error for a browser that is not signed in, naming the fix."""
    if blocked:
        return (f"impots.gouv.fr's bot manager blocked this browser ({blocked}); it is not solved or bypassed. "
                "Run the command on the Mac, where the dedicated Chrome has a window.")
    if not headless:
        return NOT_LOGGED
    if had_saved:
        return f"The saved impots.gouv.fr session was rejected (expired or signed out): {SHARE_FIX}."
    return f"Not signed in to impots.gouv.fr and no saved session on this machine: {SHARE_FIX}."


# ---------------------------------------------------------------------------
# Saved session and the vault contract
# ---------------------------------------------------------------------------

def broker_helper() -> str:
    """Path of the optional `claudine-secret` vault broker."""
    return shutil.which("claudine-secret") or str(Path.home() / ".local/bin/claudine-secret")


def auth_broker(operation: str, config: dict | None = None) -> dict:
    """Talk to the vault broker; the session travels on stdin, never argv. {} when unavailable."""
    args = [broker_helper(), "auth", operation, CONNECTOR]
    if operation == "status":
        args.append("--json")
    try:
        result = subprocess.run(args, input=json.dumps(config) if config is not None else None,
                                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode not in (0, 3) or not result.stdout.strip():
        return {}
    if operation == "load" and result.returncode != 0:
        return {}
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def pending_marker() -> Path:
    return CONFIG_PATH.with_suffix(".pending")


def read_local_config() -> dict:
    """The working copy, or {} when absent or unreadable."""
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_config() -> dict:
    """A login not yet synced first, then the vault, then the local working copy."""
    if pending_marker().exists() and CONFIG_PATH.exists():
        return read_local_config()
    vault = auth_broker("load")
    if vault.get("cookies"):
        return vault
    return read_local_config()


def save_config(cfg: dict) -> None:
    """Atomic chmod-600 write of the working copy, marked pending until `impots auth-sync`.

    The vault is never written here, so a login never prompts for 1Password.
    """
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    marker = pending_marker()
    marker.touch(mode=0o600)
    fd, tmp = tempfile.mkstemp(prefix=".auth-", dir=CONFIG_PATH.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(cfg, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_PATH)
    finally:
        Path(tmp).unlink(missing_ok=True)
    if not Path(broker_helper()).exists():
        marker.unlink(missing_ok=True)  # no vault on this machine: the local file is the source
    else:
        log.info("session saved locally; run `impots auth-sync` to share it through the vault")


def save_session(tab: "Tab") -> bool:
    """Save the browser's DGFiP session when it differs from the working copy; True when saved."""
    cookies = session_cookies(tab.cookies(), time.time())
    if not cookies or same_session(cookies, read_local_config().get("cookies") or []):
        return False
    save_config({"cookies": cookies, "saved_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
    log.info("session saved (%d cookies)", len(cookies))
    return True


# ---------------------------------------------------------------------------
# CDP plumbing
# ---------------------------------------------------------------------------

def _http_json(url: str, method: str = "GET"):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def _targets_or_none(cdp_url: str) -> list[dict] | None:
    try:
        return _http_json(cdp_url.rstrip("/") + "/json")
    except Exception:  # noqa: BLE001 — any failure means "no Chrome there"
        return None


def _chrome_binary() -> str | None:
    for p in CHROME_PATHS:
        if Path(p).exists():
            return p
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        if found := shutil.which(name):
            return found
    return None


def _launch_chrome(cdp_url: str, url: str, headless: bool) -> None:
    port = urllib.parse.urlparse(cdp_url).port or 9224
    binary = _chrome_binary()
    if not binary:
        raise click.ClickException(
            "Chrome not found; install Google Chrome or start one with "
            f"--remote-debugging-port={port} --user-data-dir={PROFILE_DIR}" + (" --headless=new" if headless else ""))
    log.info("starting the dedicated Chrome (profile %s, port %s%s)", PROFILE_DIR, port, ", headless" if headless else "")
    subprocess.Popen(chrome_command(binary, port, PROFILE_DIR, url, headless),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _targets(cdp_url: str, auto_launch: bool, headless: bool) -> list[dict]:
    targets = _targets_or_none(cdp_url)
    if targets is not None:
        return targets
    host = urllib.parse.urlparse(cdp_url).hostname
    if not auto_launch or host not in ("localhost", "127.0.0.1", "::1"):
        raise click.ClickException(f"No Chrome DevTools at {cdp_url}; drop --no-launch or start Chrome.")
    # Headless starts blank so a saved session can be set before the first page load.
    _launch_chrome(cdp_url, "about:blank" if headless else HOME_URL, headless)
    for _ in range(40):
        time.sleep(0.5)
        if (targets := _targets_or_none(cdp_url)) is not None:
            return targets
    raise click.ClickException("Chrome started but its DevTools port never opened.")


class Tab:
    """One Chrome tab driven over its CDP websocket."""

    def __init__(self, ws_url: str, headless: bool = False):
        # Chrome rejects the handshake when an Origin header is present.
        self.ws = websocket.create_connection(ws_url, timeout=180, suppress_origin=True)
        self._id = 0
        self.headless = headless

    def cookies(self) -> list[dict]:
        """The browser's cookies for the DGFiP hosts."""
        return self.call("Network.getCookies", {"urls": SESSION_URLS}).get("cookies", [])

    def set_cookies(self, cookies: list[dict]) -> None:
        self.call("Network.setCookies", {"cookies": [cdp_cookie(c) for c in cookies]})

    def call(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise click.ClickException(f"CDP {method}: {msg['error'].get('message')}")
                return msg.get("result", {})

    def ev(self, expression: str):
        res = self.call("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True, "returnByValue": True})
        if "exceptionDetails" in res:
            detail = res["exceptionDetails"].get("exception", {}).get("description") or res["exceptionDetails"].get("text")
            raise click.ClickException(f"page error: {str(detail)[:300]}")
        return res.get("result", {}).get("value")

    def navigate(self, url: str, timeout: float = 30) -> str:
        self.call("Page.enable")
        self.call("Page.navigate", {"url": url})
        deadline = time.time() + timeout
        time.sleep(0.5)
        while time.time() < deadline:
            try:
                if self.ev("document.readyState") == "complete":
                    break
            except click.ClickException:
                pass  # context swapped mid-navigation
            time.sleep(0.3)
        return self.ev("location.href")

    def wait_ajax(self) -> None:
        if not self.ev(WAIT_JS):
            raise click.ClickException("the messagerie did not answer within 30 s; retry.")
        time.sleep(0.3)

    def fetch_b64(self, url: str, opts: dict | None = None) -> dict:
        js = FETCH_B64_JS.replace("__URL__", json.dumps(url)).replace("__OPTS__", json.dumps(opts or {}))
        return json.loads(self.ev(js))

    def set_files(self, selector: str, files: list[str]) -> None:
        self.call("DOM.enable")
        root = self.call("DOM.getDocument", {"depth": 0})["root"]["nodeId"]
        node = self.call("DOM.querySelector", {"nodeId": root, "selector": selector})["nodeId"]
        if not node:
            raise click.ClickException(f"file input {selector} not found on the page")
        self.call("DOM.setFileInputFiles", {"nodeId": node, "files": files})


def open_tab(ctx: click.Context) -> Tab:
    """Attach to an impots tab of the dedicated Chrome, opening one if needed."""
    o = ctx.obj
    targets = _targets(o["cdp_url"], o["auto_launch"], o["headless"])
    pages = [t for t in targets if t.get("type") == "page"]
    mine = [t for t in pages if "impots.gouv.fr" in (t.get("url") or "")]
    if mine:
        target = mine[0]
    else:
        # A blank tab, so a saved session can be set before the first page load.
        target = _http_json(o["cdp_url"].rstrip("/") + "/json/new?about:blank", "PUT")
        time.sleep(1)
    return Tab(target["webSocketDebuggerUrl"], o["headless"])


# Fetches the home page in the tab; a network error reads as status 0.
PROBE_JS = """(async()=>{try{const r=await fetch('/enp/accueilensupres.do');
 return JSON.stringify({status:r.status, url:r.url, html:await r.text()});}
 catch(e){return JSON.stringify({status:0, url:'', html:''});}})()"""
# Status of the page currently shown (Chrome's Navigation Timing).
NAV_STATUS_JS = "(performance.getEntriesByType('navigation')[0]||{}).responseStatus||null"


def _probe(tab: Tab) -> dict:
    """Load the portal and report {signed_in, blocked}; `blocked` is evidence of a bot-manager page."""
    href = tab.ev("location.href") or ""
    if not href.startswith(ORIGIN):
        href = tab.navigate(HOME_URL)
    title = tab.ev("document.title") or ""
    if href.startswith(ORIGIN):
        data = json.loads(tab.ev(PROBE_JS))
    else:
        data = {"status": tab.ev(NAV_STATUS_JS), "url": href,
                "html": tab.ev("document.documentElement.outerHTML") or ""}
    signed_in = data["url"].startswith(ORIGIN) and parse_logged_in(data["html"])
    blocked = None if signed_in else block_evidence(data["status"], data["url"] or href, title)
    return {"signed_in": signed_in, "blocked": blocked}


def ensure_on_site(tab: Tab) -> None:
    """Be on a logged-in cfspart page, so in-page fetches carry the session.

    The browser's own session wins. When it has none, or a dead one, the saved
    session (pending login, vault, then local copy) is set over CDP and tried.
    """
    probe = _probe(tab) if tab.cookies() else {"signed_in": False, "blocked": None}
    if probe["signed_in"]:
        return
    saved = load_config().get("cookies") or []
    if saved and not same_session(saved, session_cookies(tab.cookies(), time.time())):
        log.info("loading the saved impots.gouv.fr session")
        tab.set_cookies(saved)
        probe = _probe(tab)
        if probe["signed_in"]:
            return
    raise click.ClickException(not_signed_in_message(probe["blocked"], bool(saved), tab.headless))


def open_messagerie(tab: Tab) -> None:
    ensure_on_site(tab)
    href = tab.navigate(MSG_URL)
    if "portailpart" not in href and "gaia2" not in href:
        raise click.ClickException(NOT_LOGGED)
    tab.wait_ajax()


def load_all_demandes(tab: Tab) -> list[dict]:
    """Every demande, walking the paginator when there are more than one page."""
    html = tab.ev("document.documentElement.outerHTML")
    rows = parse_demandes(html)
    pages = tab.ev("(()=>{const w=PF('listeDemandesUsager'); return w&&w.paginator? w.paginator.cfg.pageCount:1})()") or 1
    for page in range(1, min(int(pages), 50)):
        tab.ev(f"PF('listeDemandesUsager').paginator.setPage({page})")
        tab.wait_ajax()
        rows += parse_demandes(tab.ev("document.documentElement.outerHTML"))
    if pages > 50:
        raise click.ClickException("more than 50 pages of demandes; the page cap was reached.")
    return rows


def goto_demande(tab: Tab, demande_id: str) -> None:
    """Show the page holding a demande and expand its row."""
    for _ in range(50):
        found = tab.ev(f"""(()=>{{const tr=document.querySelector('tr[data-rk="{demande_id}"]');
            if(!tr) return null; const a=tr.querySelector('a[id$=":numDemande"]');
            const open = tr.nextElementSibling && tr.nextElementSibling.classList.contains('ui-expanded-row-content');
            if(!open) a.click(); return true;}})()""")
        if found:
            tab.wait_ajax()
            return
        more = tab.ev("""(()=>{const p=PF('listeDemandesUsager').paginator; if(!p) return false;
            const n=p.getCurrentPage()+1; if(n>=p.cfg.pageCount) return false; p.setPage(n); return true;})()""")
        if not more:
            break
        tab.wait_ajax()
    raise click.ClickException(f"demande {demande_id} not found; list ids with `impots messages`.")


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def emit(data, as_json: bool, render) -> None:
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        render(data)


def write_file(dest: Path, b64: str) -> int:
    data = base64.b64decode(b64)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return len(data)


def unique_path(dest: Path) -> Path:
    if not dest.exists():
        return dest
    for i in range(2, 1000):
        cand = dest.with_name(f"{dest.stem}_{i}{dest.suffix}")
        if not cand.exists():
            return cand
    raise click.ClickException(f"too many files named like {dest}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@click.group(epilog="\b\nExamples:\n  impots documents\n  impots download --all\n  impots messages\n  impots message 1234567890")
@click.option("--cdp-url", default=DEFAULT_CDP, show_default=True, help="DevTools URL of the dedicated Chrome.")
@click.option("--launch/--no-launch", "auto_launch", default=True, show_default=True,
              help="Start the dedicated Chrome when it is not running.")
@click.option("--headless/--headed", default=headless_default(sys.platform, dict(os.environ)), show_default="headless on "
              "Linux without a display, or per IMPOTS_HEADLESS=1/0",
              help="Start the dedicated Chrome without a window. Nobody can sign in then: the session comes "
                   "from the Mac through `impots auth-sync`.")
@click.option("--debug", is_flag=True, help="Log debug details to stderr.")
@click.pass_context
def cli(ctx: click.Context, cdp_url: str, auto_launch: bool, headless: bool, debug: bool) -> None:
    """Documents and messagerie sécurisée of impots.gouv.fr (espace particulier)."""
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO,
                        format="%(message)s", stream=sys.stderr)
    ctx.obj = {"cdp_url": cdp_url, "auto_launch": auto_launch, "headless": headless}


@cli.command(epilog="\b\nExamples:\n  impots login\n  impots login --timeout 600")
@click.option("--timeout", default=300, show_default=True, help="Seconds to wait for the sign-in.")
@click.pass_context
def login(ctx: click.Context, timeout: int) -> None:
    """Open the dedicated Chrome on the login page, wait for the sign-in, then save the session.

    The session goes to ~/.config/impots-cli/config.json; `impots auth-sync`
    then shares it through the vault with the machines with no display.
    """
    if ctx.obj["headless"]:
        raise click.ClickException(f"Chrome runs headless here, so nobody can sign in: {SHARE_FIX}; "
                                   "this machine then loads that session.")
    tab = open_tab(ctx)
    tab.navigate(HOME_URL)
    tab.call("Page.bringToFront")
    log.info("Sign in in the Chrome window (numéro fiscal + mot de passe, or FranceConnect)…")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            href = tab.ev("location.href") or ""
            html = (tab.ev("document.documentElement.outerHTML") or "") if href.startswith(ORIGIN) else ""
        except click.ClickException:
            html = ""
        if parse_logged_in(html):
            save_session(tab)
            click.echo("signed in")
            return
        time.sleep(2)
    raise click.ClickException(f"not signed in after {timeout} s; re-run `impots login`.")


@cli.command(epilog="\b\nExamples:\n  impots connect\n  impots connect --json")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.pass_context
def connect(ctx: click.Context, as_json: bool) -> None:
    """Open the dedicated Chrome on impots.gouv.fr and report whether it is signed in (returns at once).

    When it is not, the window shows the login page: sign in there (numéro
    fiscal + mot de passe, or FranceConnect), then run any command.
    """
    tab = open_tab(ctx)
    try:
        ensure_on_site(tab)
        home = parse_home(tab.ev("(async()=>await (await fetch('/enp/accueilensupres.do')).text())()"))
        save_session(tab)
        next_step = None
    except click.ClickException as exc:
        home = None
        if ctx.obj["headless"]:
            next_step = str(exc.message)
        else:
            tab.navigate(HOME_URL)
            tab.call("Page.bringToFront")
            next_step = ("Sign in in the Chrome window that just opened on the impots.gouv.fr login page "
                         "(numéro fiscal + mot de passe, or FranceConnect), then ask again.")
    data = {
        "connected": home is not None,
        "name": (home or {}).get("name"),
        "unread_messages": (home or {}).get("unread_messages"),
        "next": next_step,
    }
    emit(data, as_json, lambda d: click.echo(
        f"connected\t{d['name']}" if d["connected"] else f"not signed in\t{d['next']}"))


@cli.command(epilog="\b\nExamples:\n  impots whoami\n  impots whoami --json")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.pass_context
def whoami(ctx: click.Context, as_json: bool) -> None:
    """Show the signed-in account: name, numéro fiscal, unread messages."""
    tab = open_tab(ctx)
    ensure_on_site(tab)
    home = parse_home(tab.ev("(async()=>await (await fetch('/enp/accueilensupres.do')).text())()"))
    msg_html = tab.ev(f"(async()=>await (await fetch({json.dumps(MSG_URL)})).text())()")
    data = {**home, "fiscal_number": parse_fiscal_number(msg_html)}
    emit(data, as_json, lambda d: click.echo(
        f"{d['name']}\t{d['fiscal_number']}\t{d['unread_messages']} unread message(s)"))


@cli.command("auth-status", epilog="\b\nExamples:\n  impots auth-status\n  impots auth-status --json")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
def auth_status(as_json: bool) -> None:
    """Where the saved session lives: vault, local copy, pending sync (no secrets)."""
    local = read_local_config()
    meta = auth_broker("status") or {"connector": CONNECTOR, "source": "local" if local else "none",
                                     "pending": False, "last_sync": None}
    meta.update(local=CONFIG_PATH.exists(), saved_at=local.get("saved_at"))
    if pending_marker().exists():
        meta.update(source="pending", pending=True)
    if as_json:
        click.echo(json.dumps(meta))
    else:
        click.echo(f"{meta.get('source')}; pending={meta.get('pending')}; local={meta['local']}; "
                   f"saved_at={meta['saved_at']}; last_sync={meta.get('last_sync')}")


@cli.command("auth-sync", epilog="\b\nExamples:\n  impots auth-sync")
def auth_sync() -> None:
    """Push the locally saved session to the vault; exits 3 while the sync is still pending."""
    cfg = read_local_config()
    if not cfg.get("cookies"):
        raise click.ClickException("no saved session to synchronize; sign in on the Mac with `impots login` first.")
    meta = auth_broker("save", cfg)
    if not meta:
        raise click.ClickException("vault broker `claudine-secret` unavailable; the local session is kept. "
                                   "Retry `impots auth-sync` once it is installed and unlocked.")
    if meta.get("source") == "vault" and not meta.get("pending"):
        pending_marker().unlink(missing_ok=True)
    click.echo(json.dumps(meta))
    if meta.get("pending"):
        raise click.exceptions.Exit(3)


@cli.command(epilog="\b\nExamples:\n  impots documents\n  impots documents --year 2026\n"
                    "  impots documents --match 'avis d.impôt' --json")
@click.option("--year", type=int, multiple=True, help="Only these years (repeatable).")
@click.option("--match", help="Case-insensitive regex on the label (client-side).")
@click.option("--limit", type=int, default=0, help="At most N documents (0 = all).")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.pass_context
def documents(ctx: click.Context, year: tuple[int, ...], match: str | None, limit: int, as_json: bool) -> None:
    """List the documents of the "Documents" page, newest year first."""
    docs = _list_documents(ctx, year, match)
    if limit:
        docs = docs[:limit]
    for d in docs:
        d.pop("token")

    def render(rows):
        for d in rows:
            desc = f" — {d['description']}" if d["description"] else ""
            click.echo(f"{d['year']}  {d['label']}{desc}\t{d['id']}")
    emit(docs, as_json, render)


def _list_documents(ctx: click.Context, years=(), match: str | None = None, tab: Tab | None = None) -> list[dict]:
    tab = tab or open_tab(ctx)
    ensure_on_site(tab)
    res = tab.fetch_b64(DOCS_URL)
    if not res["url"].startswith(ORIGIN):
        raise click.ClickException(NOT_LOGGED)
    docs = parse_documents(base64.b64decode(res["b64"]).decode("utf-8", "replace"))
    if years:
        docs = [d for d in docs if d["year"] in years]
    if match:
        rx = re.compile(match, re.I)
        docs = [d for d in docs if rx.search(d["label"]) or rx.search(d["description"])]
    return docs


@cli.command(epilog="\b\nExamples:\n  impots download --all\n  impots download --year 2025 --year 2026 -o ~/Taxes\n"
                    "  impots download 0123456789 abcdef0123\n  impots download --match 'taxe fonci' --json")
@click.argument("ids", nargs=-1)
@click.option("--all", "all_", is_flag=True, help="Every document of every year.")
@click.option("--year", type=int, multiple=True, help="Only these years (repeatable).")
@click.option("--match", help="Case-insensitive regex on the label (client-side).")
@click.option("-o", "--out", "out_dir", type=click.Path(file_okay=False, path_type=Path),
              default=DOWNLOAD_DIR, show_default=True, help="Target directory (one sub-folder per year).")
@click.option("--force", is_flag=True, help="Re-download files that already exist.")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.pass_context
def download(ctx, ids, all_, year, match, out_dir: Path, force: bool, as_json: bool) -> None:
    """Download documents as PDF into OUT/<year>/<label>.pdf (existing files are skipped)."""
    if not (ids or all_ or year or match):
        raise click.UsageError("say what to download: IDS, --all, --year or --match "
                               "(e.g. `impots download --all`).")
    tab = open_tab(ctx)
    docs = _list_documents(ctx, year, match, tab)
    if ids:
        known = {d["id"] for d in docs}
        missing = [i for i in ids if i not in known]
        if missing:
            raise click.ClickException(f"unknown document id(s) {', '.join(missing)}; list them with `impots documents`.")
        docs = [d for d in docs if d["id"] in ids]
    out_dir = out_dir.expanduser()
    results = []
    for d in docs:
        dest = out_dir / d["file"]
        if dest.exists() and not force:
            results.append({"id": d["id"], "path": str(dest.resolve()), "status": "exists"})
            continue
        res = tab.fetch_b64(f"{ORIGIN}/enp/Affichage_Document_PDF?idEnsua={d['token']}")
        if res["status"] != 200 or "pdf" not in (res["ct"] or ""):
            if not res["url"].startswith(ORIGIN):
                raise click.ClickException(NOT_LOGGED)
            log.warning("skip %s (%s): HTTP %s %s", d["id"], d["label"], res["status"], res["ct"])
            results.append({"id": d["id"], "path": None, "status": f"error {res['status']}"})
            continue
        size = write_file(dest, res["b64"])
        log.info("%s  %s (%d kB)", d["year"], d["label"], size // 1024)
        results.append({"id": d["id"], "path": str(dest.resolve()), "status": "downloaded", "bytes": size})

    def render(rows):
        for r in rows:
            click.echo(f"{r['status']}\t{r['path']}\t{r['id']}")
    emit(results, as_json, render)


@cli.command(epilog="\b\nExamples:\n  impots messages\n  impots messages --unread\n  impots messages --limit 5 --json")
@click.option("--unread", is_flag=True, help="Only demandes with unread replies.")
@click.option("--limit", type=int, default=0, help="At most N demandes (0 = all).")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.pass_context
def messages(ctx: click.Context, unread: bool, limit: int, as_json: bool) -> None:
    """List the demandes (threads) of the messagerie, latest message first."""
    tab = open_tab(ctx)
    open_messagerie(tab)
    rows = load_all_demandes(tab)
    rows.sort(key=lambda r: (r["last_message"] or "", r["id"]), reverse=True)
    if unread:
        rows = [r for r in rows if r["unread"]]
    if limit:
        rows = rows[:limit]
    for r in rows:
        r.pop("index")

    def render(rs):
        for r in rs:
            flag = "● " if r["unread"] else ""
            click.echo(f"{r['last_message']}  {flag}{r['subject']} — {r['service']} — {r['status']}\t{r['id']}")
    emit(rows, as_json, render)


@cli.command(epilog="\b\nExamples:\n  impots message 1234567890\n  impots message 1234567890 1234567891 --json\n"
                    "  impots message 1234567890 --save -o ~/Taxes/messagerie")
@click.argument("ids", nargs=-1, required=True)
@click.option("--save", is_flag=True, help="Also download attachments and receipts (accusés de réception).")
@click.option("-o", "--out", "out_dir", type=click.Path(file_okay=False, path_type=Path),
              default=DOWNLOAD_DIR / "messagerie", show_default=True, help="Target directory for --save.")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.pass_context
def message(ctx, ids, save: bool, out_dir: Path, as_json: bool) -> None:
    """Read one or more demandes: every message, oldest first, with attachments.

    Opening a demande marks its replies as read on the site.
    """
    tab = open_tab(ctx)
    open_messagerie(tab)
    threads = []
    for did in ids:
        goto_demande(tab, did)
        thread = parse_thread(tab.ev("document.documentElement.outerHTML"), did)
        if save:
            _save_thread_files(tab, thread, out_dir.expanduser() / did)
        for m in thread["messages"]:
            for a in m["attachments"]:
                a.pop("link")
            m["has_receipt"] = bool(m.pop("receipt_link"))
        threads.append(thread)

    def render(ts):
        for t in ts:
            click.echo(f"# demande {t['id']}{' (closed)' if t['closed'] else ''}")
            for m in t["messages"]:
                click.echo(f"\n## {m['date']}  {m['from']} → {m['to']}  [{m['title']}]")
                click.echo(m["body"])
                if m["signature"]:
                    click.echo(f"-- {m['signature']}")
                for a in m["attachments"]:
                    click.echo(f"📎 {a['name']}" + (f"\t{a['path']}" if a.get("path") else ""))
                if m.get("receipt_path"):
                    click.echo(f"accusé de réception\t{m['receipt_path']}")
            click.echo("")
    emit(threads, as_json, render)


def _save_thread_files(tab: Tab, thread: dict, folder: Path) -> None:
    for m in thread["messages"]:
        links = [(a, a["link"], a["name"]) for a in m["attachments"]]
        if m["receipt_link"]:
            links.append((m, m["receipt_link"], f"Accuse_de_reception_{m['date']}_{m['id']}.pdf"))
        for holder, link, name in links:
            js = FORM_DOWNLOAD_JS.replace("__ID__", json.dumps(link))
            res = json.loads(tab.ev(js))
            if res["status"] != 200 or "html" in (res["ct"] or ""):
                log.warning("could not download %s (HTTP %s)", name, res["status"])
                continue
            if holder is not m:
                name = filename_from_cd(res["cd"], name)
            dest = folder / name
            if dest.exists():
                holder_key = "receipt_path" if holder is m else "path"
                holder[holder_key] = str(dest.resolve())
                continue
            write_file(dest, res["b64"])
            holder["receipt_path" if holder is m else "path"] = str(dest.resolve())
            log.info("saved %s", dest)


@cli.command(epilog="\b\nExamples:\n  impots topics\n  impots topics --json")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.pass_context
def topics(ctx: click.Context, as_json: bool) -> None:
    """List the subjects a new demande can be filed under (codes for `send --topic`)."""
    tab = open_tab(ctx)
    open_messagerie(tab)
    rows = parse_topics(tab.ev("document.documentElement.outerHTML"))

    def render(rs):
        for r in rs:
            click.echo(f"{r['code']:>3}  {r['label']}  ({r['category']})\t{r['menu_id']}")
    emit(rows, as_json, render)


@cli.command(epilog="\b\nExamples:\n  impots send --topic 14 --body 'Bonjour, …'\n"
                    "  impots send --topic 14 --body-file demande.txt --attach avis.pdf --yes\n"
                    "  impots send --topic 43 --body-file q.txt --json")
@click.option("--topic", "code", type=int, required=True, help="Subject code from `impots topics`.")
@click.option("--menu-id", help="Pick one entry when a code appears under several categories (see `impots topics`).")
@click.option("--body", help="Message text.")
@click.option("--body-file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="Read the message text from a file.")
@click.option("--attach", "attach", multiple=True, type=click.Path(path_type=Path),
              help="File to attach (repeatable; PDF/JPEG/TIFF/PNG/XLS/XLSX/ODS/ODT, 20 MB total).")
@click.option("--yes", is_flag=True, help="Really send. Without it: fill the form up to the recap, then abandon.")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.pass_context
def send(ctx, code: int, menu_id: str | None, body: str | None, body_file: Path | None,
         attach: tuple[Path, ...], yes: bool, as_json: bool) -> None:
    """File a new demande in the messagerie (dry run unless --yes).

    The dry run goes through the site's own validation and prints the recap
    the DGFiP would receive, then abandons the form: nothing is sent or saved.
    """
    if bool(body) == bool(body_file):
        raise click.UsageError("give exactly one of --body or --body-file "
                               "(e.g. `impots send --topic 14 --body 'Bonjour…'`).")
    text = body if body is not None else body_file.read_text()
    if not text.strip():
        raise click.BadParameter("the message is empty", param_hint="--body")
    paths = [p.expanduser() for p in attach]
    check_attachments(paths)

    tab = open_tab(ctx)
    open_messagerie(tab)
    # Snapshot taken before sending: a send counts only once a new demande shows up.
    before = {d["id"] for d in load_all_demandes(tab)} if yes else set()
    if yes:
        open_messagerie(tab)
    entries = [t for t in parse_topics(tab.ev("document.documentElement.outerHTML")) if t["code"] == code]
    if menu_id:
        entries = [t for t in entries if t["menu_id"] == menu_id]
    if not entries:
        raise click.ClickException(f"unknown topic {code}; list them with `impots topics`.")
    topic = entries[0]
    clicked = tab.ev(f"""(()=>{{const a=[...document.querySelectorAll('#menu a[onclick*="codeDemande"]')]
        .find(a=>a.getAttribute('onclick').includes('value:"{code}"') && a.getAttribute('onclick').includes('|{topic["menu_id"]}"'));
        if(!a) return false; a.click(); return true;}})()""")
    if not clicked:
        raise click.ClickException(f"topic {code} is not clickable in the menu; check `impots topics`.")
    tab.wait_ajax()
    form = tab.ev("""JSON.stringify((()=>{const f=document.getElementById('formulaire'); if(!f) return null;
        return [...f.querySelectorAll('input:not([type=hidden]):not([type=file]), select, textarea')]
          .filter(e=>e.offsetParent && !e.closest('.ql-tooltip') && !e.closest('.ui-dialog')).map(e=>e.id||e.name);})())""")
    fields = json.loads(form)
    if fields is None:
        raise click.ClickException(f"topic {code} did not open a form; it may need the website.")
    if fields:
        _abandon(tab)
        raise click.ClickException(
            f"topic {code} has extra form fields ({', '.join(fields)}) this CLI does not fill; "
            "use topic 14 or the website.")
    ok = tab.ev(f"""(()=>{{const w=PF('widget_formulaire_texte'); if(!w||!w.editor) return false;
        w.editor.setText({json.dumps(text)}); return true;}})()""")
    if not ok:
        _abandon(tab)
        raise click.ClickException("message editor not found on the form; the site layout changed.")

    uploaded = []
    with tempfile.TemporaryDirectory() as tmp:
        for p in paths:
            safe = Path(tmp) / safe_attachment_name(p)
            shutil.copyfile(p, safe)
            tab.set_files("#formulaire\\:pjUpload_input", [str(safe)])
            time.sleep(0.5)
            tab.wait_ajax()
            listed = tab.ev("document.getElementById('formulaire:zonePJ').innerText") or ""
            if safe.name not in listed:
                err = tab.ev("(document.querySelector('#formulaire .ui-messages-error, #formulaire .ui-message-error')||{}).innerText||''")
                _abandon(tab)
                raise click.ClickException(f"upload of {p.name} was refused: {_clean(err) or 'no reason given'}")
            uploaded.append(safe.name)

    tab.ev("document.getElementById('formulaire:validerFormBtn').click()")
    tab.wait_ajax()
    if not tab.ev("!!document.getElementById('creatDmdBtnForm:creationDmdBtn')"):
        err = tab.ev("(document.querySelector('#formulaire')||document.body).innerText") or ""
        _abandon(tab)
        raise click.ClickException(f"the site rejected the form: {_clean(err)[:300]}")
    recap = parse_recap(tab.ev("(document.querySelector('#contenu')||document.body).innerText") or "")
    result = {"topic": code, "label": topic["label"], "attachments": uploaded, "sent": False,
              "recap": recap}
    if not yes:
        _abandon(tab)
        log.info("dry run: form validated by the site, then abandoned. Add --yes to send.")
    else:
        tab.ev("document.getElementById('creatDmdBtnForm:creationDmdBtn').click()")
        tab.wait_ajax()
        # "Envoyer" only opens the "Confirmez-vous cet envoi ?" dialog; "Oui" sends.
        if not _click_visible(tab, SEND_CONFIRM_BTN):
            _abandon(tab)
            raise click.ClickException("the send confirmation dialog did not open; nothing was sent.")
        tab.wait_ajax()
        page = tab.ev("(document.querySelector('#contenu')||document.body).innerText") or ""
        log.debug("page after send click: %s", _clean(page)[:600])
        # The page text echoes the message body, so any number read from it is
        # unreliable; the new row in "Mes échanges" is the only confirmation.
        created = None
        for attempt in range(SEND_CHECKS):
            open_messagerie(tab)
            created = new_demande(before, load_all_demandes(tab))
            if created:
                break
            if attempt < SEND_CHECKS - 1:
                time.sleep(SEND_CHECK_DELAY)
        if not created:
            raise click.ClickException(
                "send NOT confirmed: no new demande appeared in « Mes échanges ». It may still "
                "have gone through: check the website before sending again (duplicates are "
                "possible). Run with --debug to see the page shown after the click.")
        result.update({"sent": True, "demande": created["id"], "service": created["service"],
                       "subject": created["subject"]})

    def render(r):
        if r["sent"]:
            click.echo(f"sent\t{r['demande']}")
        else:
            click.echo(f"DRY RUN (nothing sent) — topic {r['topic']}: {r['label']}")
            click.echo(r["recap"])
    emit(result, as_json, render)


def _click_visible(tab: Tab, element_id: str, tries: int = 20) -> bool:
    """Click `element_id` once it is displayed (dialogs open with an animation)."""
    for _ in range(tries):
        if tab.ev(f"(()=>{{const b=document.getElementById('{element_id}'); return !!(b && b.offsetParent);}})()"):
            tab.ev(f"document.getElementById('{element_id}').click()")
            return True
        time.sleep(0.25)
    return False


def _abandon(tab: Tab) -> None:
    """Leave the compose form without sending or saving a draft."""
    for btn in ("creatDmdBtnForm:abandoonerDmdBtn", "formulaire:abandonnerBrouillonFormBtn"):
        if tab.ev(f"!!document.getElementById('{btn}')"):
            tab.ev(f"document.getElementById('{btn}').click()")
            tab.wait_ajax()
            break
    for confirm in ("dlgFormAbandon:confirmerAbandonDmdBtnDlg", "dlgFormAbandonSaisie:ConfirmerAbandonnerBtnDlg"):
        if tab.ev(f"(()=>{{const b=document.getElementById('{confirm}'); return !!(b && b.offsetParent);}})()"):
            tab.ev(f"document.getElementById('{confirm}').click()")
            tab.wait_ajax()
            break


if __name__ == "__main__":
    cli()
