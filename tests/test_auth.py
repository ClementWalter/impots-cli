"""Offline tests for the saved session: cookie selection, the vault contract, headless Chrome.

The vault broker is either absent (conftest) or a stub returning canned
metadata; no test touches the real ~/.config/impots-cli or 1Password.
"""

import json
import os
import stat
import sys
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import impots_cli as ic  # noqa: E402

NOW = 1_800_000_000.0


def cdp(name, value="v", domain="cfspart.impots.gouv.fr", path="/", expires=-1, **extra):
    """A cookie as Network.getCookies returns it."""
    return {"name": name, "value": value, "domain": domain, "path": path, "expires": expires,
            "secure": True, "httpOnly": True, "sameSite": "Lax", "size": 10, "session": expires < 0, **extra}


SAVED = [{"name": "fsdgfippart", "value": "saved", "domain": ".cfspart.impots.gouv.fr", "path": "/",
          "secure": True, "httpOnly": True}]


# -- headless and the Chrome command line ------------------------------------

@pytest.mark.parametrize("platform,environ,expected", [
    ("linux", {}, True),
    ("linux", {"DISPLAY": ":0"}, False),
    ("linux", {"WAYLAND_DISPLAY": "wayland-0"}, False),
    ("darwin", {}, False),
    ("darwin", {"IMPOTS_HEADLESS": "1"}, True),
    ("linux", {"IMPOTS_HEADLESS": "0"}, False),
])
def test_headless_default(platform, environ, expected):
    assert ic.headless_default(platform, environ) is expected


def test_chrome_command_headless_flag():
    assert "--headless=new" in ic.chrome_command("chrome", 9224, Path("/p"), "about:blank", headless=True)


def test_chrome_command_headed_has_no_headless_flag():
    assert "--headless=new" not in ic.chrome_command("chrome", 9224, Path("/p"), "about:blank", headless=False)


def test_chrome_command_ends_with_url():
    assert ic.chrome_command("chrome", 9224, Path("/p"), "about:blank", headless=True)[-1] == "about:blank"


# -- which cookies make up the session ---------------------------------------

@pytest.mark.parametrize("name", ["__uzma", "incap_ses_978_1", "visid_incap_1", "nlbi_1"])
def test_session_cookies_drop_bot_manager_state(name):
    assert ic.session_cookies([cdp(name)], NOW) == []


def test_session_cookies_drop_other_sites():
    assert ic.session_cookies([cdp("sid", domain="example.org")], NOW) == []


def test_session_cookies_drop_expired():
    assert ic.session_cookies([cdp("ctxcfs", expires=NOW - 1)], NOW) == []


def test_session_cookies_keep_one_per_path():
    raw = [cdp("JSESSIONID", path="/enp"), cdp("JSESSIONID", path="/gaia2-zu-mapi")]
    assert len(ic.session_cookies(raw, NOW)) == 2


def test_session_cookie_without_expiry_stays_a_session_cookie():
    assert "expires" not in ic.session_cookies([cdp("fsdgfippart")], NOW)[0]


def test_session_cookie_keeps_future_expiry():
    assert ic.session_cookies([cdp("cfsotp", expires=NOW + 60)], NOW)[0]["expires"] == NOW + 60


def test_session_cookie_drops_cdp_only_fields():
    assert set(ic.session_cookies([cdp("ensu")], NOW)[0]) == {
        "name", "value", "domain", "path", "secure", "httpOnly", "sameSite"}


def test_same_session_ignores_order():
    a = ic.session_cookies([cdp("a"), cdp("b")], NOW)
    assert ic.same_session(a, list(reversed(a)))


def test_same_session_sees_a_new_value():
    assert not ic.same_session(ic.session_cookies([cdp("a", "1")], NOW), ic.session_cookies([cdp("a", "2")], NOW))


def test_cdp_cookie_host_only_goes_through_url():
    assert ic.cdp_cookie({"name": "n", "value": "v", "domain": "cfspart.impots.gouv.fr", "path": "/enp"})["url"] \
        == "https://cfspart.impots.gouv.fr/enp"


def test_cdp_cookie_host_only_has_no_domain():
    assert "domain" not in ic.cdp_cookie({"name": "n", "value": "v", "domain": "cfspart.impots.gouv.fr", "path": "/"})


def test_cdp_cookie_dotted_domain_kept():
    assert ic.cdp_cookie(SAVED[0])["domain"] == ".cfspart.impots.gouv.fr"


# -- block evidence and error messages ----------------------------------------

def test_block_evidence_none_for_login_page():
    assert ic.block_evidence(200, "https://cfspart-idp.impots.gouv.fr/LoginMDP", "Connexion") is None


def test_block_evidence_names_radware_title():
    assert "Radware Bot Manager Captcha" in ic.block_evidence(200, "https://x.example/", "Radware Bot Manager Captcha")


def test_block_evidence_names_perfdrive_host():
    assert "validate.perfdrive.com" in ic.block_evidence(200, "https://validate.perfdrive.com/abc?ssa=1", "")


def test_block_evidence_reports_403():
    assert ic.block_evidence(403, "https://cfspart.impots.gouv.fr/enp/", "Forbidden").startswith("HTTP 403")


def test_block_evidence_omits_query_string():
    assert "ssa=" not in ic.block_evidence(200, "https://validate.perfdrive.com/abc?ssa=secret", "")


def test_message_headed_is_connect_hint():
    assert ic.not_signed_in_message(None, had_saved=True, headless=False) == ic.NOT_LOGGED


def test_message_headless_without_session_names_auth_sync():
    assert "impots auth-sync" in ic.not_signed_in_message(None, had_saved=False, headless=True)


def test_message_headless_rejected_session():
    assert "rejected" in ic.not_signed_in_message(None, had_saved=True, headless=True)


def test_message_blocked_carries_evidence():
    assert "HTTP 403" in ic.not_signed_in_message("HTTP 403, page x/", had_saved=True, headless=True)


# -- the vault contract --------------------------------------------------------

def test_save_config_is_private(isolated_session):
    ic.save_config({"cookies": SAVED})
    assert stat.S_IMODE(os.stat(ic.CONFIG_PATH).st_mode) == 0o600


def test_save_config_without_broker_clears_pending():
    ic.save_config({"cookies": SAVED})
    assert not ic.pending_marker().exists()


@pytest.fixture
def broker(monkeypatch, isolated_session):
    """A broker binary that exists, answered by a stub of `auth_broker`."""
    helper = isolated_session / "claudine-secret"
    helper.write_text("")
    monkeypatch.setattr(ic, "broker_helper", lambda: str(helper))
    answers = {}
    calls = []

    def stub(operation, config=None):
        calls.append((operation, config))
        return answers.get(operation, {})
    monkeypatch.setattr(ic, "auth_broker", stub)
    return answers, calls


def test_save_config_with_broker_leaves_pending(broker):
    ic.save_config({"cookies": SAVED})
    assert ic.pending_marker().exists()


def test_save_config_never_calls_the_broker(broker):
    ic.save_config({"cookies": SAVED})
    assert broker[1] == []


def test_save_session_never_calls_the_broker(broker):
    ic.save_session(CookieTab([cdp("fsdgfippart", "fresh")]))
    assert broker[1] == []


def test_load_config_prefers_pending_local_login(broker):
    broker[0]["load"] = {"cookies": [{**SAVED[0], "value": "vault"}]}
    ic.save_config({"cookies": SAVED})
    assert ic.load_config()["cookies"][0]["value"] == "saved"


def test_load_config_prefers_vault_once_synced(broker):
    broker[0].update(save={"source": "vault", "pending": False},
                     load={"cookies": [{**SAVED[0], "value": "vault"}]})
    ic.save_config({"cookies": SAVED})
    CliRunner().invoke(ic.cli, ["auth-sync"])
    assert ic.load_config()["cookies"][0]["value"] == "vault"


def test_load_config_falls_back_to_local():
    ic.save_config({"cookies": SAVED})
    assert ic.load_config()["cookies"] == SAVED


def test_load_config_empty_without_any_session():
    assert ic.load_config() == {}


def stub_broker_script(tmp_path: Path, body: str) -> Path:
    """An executable stand-in for claudine-secret."""
    script = tmp_path / "claudine-secret"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o700)
    return script


def test_auth_broker_sends_session_on_stdin_not_argv(monkeypatch, tmp_path):
    script = stub_broker_script(tmp_path, 'cat > "$0.stdin"; echo "$@" > "$0.argv"; echo \'{"source":"vault"}\'')
    monkeypatch.setattr(ic, "broker_helper", lambda: str(script))
    ic.auth_broker("save", {"cookies": SAVED})
    assert "saved" not in Path(f"{script}.argv").read_text()


def test_auth_broker_names_the_connector(monkeypatch, tmp_path):
    script = stub_broker_script(tmp_path, 'cat > /dev/null; echo "$@" > "$0.argv"; echo \'{}\'')
    monkeypatch.setattr(ic, "broker_helper", lambda: str(script))
    ic.auth_broker("load")
    assert Path(f"{script}.argv").read_text().split() == ["auth", "load", "impots"]


def test_auth_broker_malformed_output_is_unavailable(monkeypatch, tmp_path):
    script = stub_broker_script(tmp_path, "echo not-json")
    monkeypatch.setattr(ic, "broker_helper", lambda: str(script))
    assert ic.auth_broker("load") == {}


def test_auth_broker_failed_load_is_unavailable(monkeypatch, tmp_path):
    script = stub_broker_script(tmp_path, "echo '{\"cookies\": []}'; exit 3")
    monkeypatch.setattr(ic, "broker_helper", lambda: str(script))
    assert ic.auth_broker("load") == {}


# -- auth-status and auth-sync --------------------------------------------------

def test_auth_status_reports_pending(broker):
    ic.save_config({"cookies": SAVED})
    out = CliRunner().invoke(ic.cli, ["auth-status", "--json"]).output
    assert json.loads(out)["source"] == "pending"


def test_auth_status_never_prints_cookie_values(broker):
    ic.save_config({"cookies": SAVED})
    assert "saved" not in CliRunner().invoke(ic.cli, ["auth-status", "--json"]).output.replace("saved_at", "")


def test_auth_status_without_session():
    assert json.loads(CliRunner().invoke(ic.cli, ["auth-status", "--json"]).output)["source"] == "none"


def test_auth_sync_without_session_names_login():
    assert "impots login" in CliRunner().invoke(ic.cli, ["auth-sync"]).output


def test_auth_sync_exits_3_while_pending(broker):
    ic.save_config({"cookies": SAVED})
    broker[0]["save"] = {"source": "local", "pending": True}
    assert CliRunner().invoke(ic.cli, ["auth-sync"]).exit_code == 3


def test_auth_sync_sends_saved_session_to_broker(broker):
    ic.save_config({"cookies": SAVED})
    broker[0]["save"] = {"source": "vault", "pending": False}
    CliRunner().invoke(ic.cli, ["auth-sync"])
    assert broker[1] == [("save", {"cookies": SAVED})]


def test_auth_sync_clears_pending_once_in_vault(broker):
    ic.save_config({"cookies": SAVED})
    broker[0]["save"] = {"source": "vault", "pending": False}
    CliRunner().invoke(ic.cli, ["auth-sync"])
    assert not ic.pending_marker().exists()


def test_auth_sync_without_broker_keeps_local(broker):
    ic.save_config({"cookies": SAVED})
    broker[0]["save"] = {}
    assert "unavailable" in CliRunner().invoke(ic.cli, ["auth-sync"]).output


def test_login_headless_names_the_mac_fix():
    assert "impots auth-sync" in CliRunner().invoke(ic.cli, ["--headless", "login"]).output


# -- ensure_on_site: the profile's session first, then the saved one --------------

class CookieTab:
    """A tab exposing a cookie jar; records the cookies set over CDP."""

    def __init__(self, jar, headless=True):
        self.jar = jar
        self.headless = headless
        self.set = []

    def cookies(self):
        return self.jar

    def set_cookies(self, cookies):
        self.set.append(cookies)


@pytest.fixture
def probes(monkeypatch):
    """Queue of `_probe` answers, consumed one per page load."""
    queue = []
    monkeypatch.setattr(ic, "_probe", lambda tab: queue.pop(0))
    return queue


SIGNED_IN = {"signed_in": True, "blocked": None}
SIGNED_OUT = {"signed_in": False, "blocked": None}


def test_signed_in_profile_keeps_its_own_session(probes):
    ic.save_config({"cookies": SAVED})
    probes.append(SIGNED_IN)
    tab = CookieTab([cdp("fsdgfippart", "live", domain=".cfspart.impots.gouv.fr")])
    ic.ensure_on_site(tab)
    assert tab.set == []


def test_empty_profile_loads_saved_session(probes):
    ic.save_config({"cookies": SAVED})
    probes.append(SIGNED_IN)
    tab = CookieTab([])
    ic.ensure_on_site(tab)
    assert tab.set == [SAVED]


def test_empty_profile_skips_the_signed_out_page_load(probes):
    ic.save_config({"cookies": SAVED})
    probes.append(SIGNED_IN)
    ic.ensure_on_site(CookieTab([]))
    assert probes == []


def test_dead_profile_session_is_replaced(probes):
    ic.save_config({"cookies": SAVED})
    probes.extend([SIGNED_OUT, SIGNED_IN])
    tab = CookieTab([cdp("fsdgfippart", "dead", domain=".cfspart.impots.gouv.fr")])
    ic.ensure_on_site(tab)
    assert tab.set == [SAVED]


def test_rejected_saved_session_names_the_fix(probes):
    ic.save_config({"cookies": SAVED})
    probes.append(SIGNED_OUT)
    with pytest.raises(click.ClickException, match="rejected"):
        ic.ensure_on_site(CookieTab([]))


def test_no_session_anywhere_names_the_fix(probes):
    with pytest.raises(click.ClickException, match="impots auth-sync"):
        ic.ensure_on_site(CookieTab([]))


def test_blocked_browser_reports_evidence(probes):
    ic.save_config({"cookies": SAVED})
    probes.append({"signed_in": False, "blocked": "HTTP 403, page validate.perfdrive.com/, title «x»"})
    with pytest.raises(click.ClickException, match="perfdrive"):
        ic.ensure_on_site(CookieTab([]))


# -- save_session ------------------------------------------------------------------

def test_save_session_writes_new_session():
    ic.save_session(CookieTab([cdp("fsdgfippart", "fresh")]))
    assert ic.read_local_config()["cookies"][0]["value"] == "fresh"


def test_save_session_skips_unchanged_session(monkeypatch):
    ic.save_session(CookieTab([cdp("fsdgfippart", "fresh")]))
    monkeypatch.setattr(ic, "save_config", lambda cfg: pytest.fail("saved an unchanged session"))
    assert ic.save_session(CookieTab([cdp("fsdgfippart", "fresh")])) is False


def test_save_session_ignores_a_browser_without_session():
    assert ic.save_session(CookieTab([cdp("__uzma")])) is False
