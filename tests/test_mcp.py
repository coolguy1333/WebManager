"""The Claude connector (/mcp) and its sign-in (/oauth): only a token a
signed-in person approved opens it, it acts for that person and shows what they
may see, it changes nothing and leaks no app variables, repository addresses
or tokens."""

import base64
import hashlib
import json
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from tests import test_app as base
from webmanager import mcp, mcp_oauth
from webmanager.db import get_db

CLAUDE = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
HOST = "https://webmanager.example"


class McpBase(unittest.TestCase):
    setUp_base = base.WebManagerTestCase.setUp
    tearDown = base.WebManagerTestCase.tearDown
    add_user = base.WebManagerTestCase.add_user
    login_user = base.WebManagerTestCase.login_user
    add_repository = base.WebManagerTestCase.add_repository
    add_site = base.WebManagerTestCase.add_site
    csrf = base.WebManagerTestCase.csrf

    def setUp(self):
        self.setUp_base()
        self.admin = self.add_user("boss", "boss@example.com", is_admin=True)
        self.owner = self.add_user("owner", "owner@example.com")
        self.other = self.add_user("other", "other@example.com")
        root = Path(self.temp_directory.name) / "repo" / "public"
        root.mkdir(parents=True)
        (root / "index.html").write_text("hi", encoding="utf-8")
        self.repository = self.add_repository(self.owner, root)
        self.site = self.add_site(self.owner, self.repository, root, status="running")
        with self.app.app_context():
            database = get_db()
            database.execute(
                "UPDATE repositories SET url = 'https://bob:hunter2@git.example.com/private/shop.git' WHERE id = ?",
                (self.repository,))
            database.execute("UPDATE sites SET app_env = ?, last_error = ? WHERE id = ?",
                             (json.dumps({"API_KEY": "app-env-secret-value"}), "boom password=letmein", self.site))
            database.commit()

    # -- the sign-in, step by step -------------------------------------------
    def register(self, redirect=CLAUDE, **extra):
        return self.client.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": [redirect],
                                                         **extra})

    def authorize_params(self, client_id, redirect=CLAUDE, **overrides):
        params = {"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
                  "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "xyz",
                  "resource": f"{HOST}/mcp"}
        params.update(overrides)
        return params

    def approve(self, user_id, client_id, redirect=CLAUDE, decision="approve"):
        self.login_user(user_id)
        answer = self.client.post("/oauth/authorize", data={
            **self.authorize_params(client_id, redirect), "_csrf_token": self.csrf(), "decision": decision})
        with self.client.session_transaction() as session:
            session.clear()
        return answer

    def exchange(self, client_id, code, redirect=CLAUDE, verifier=VERIFIER):
        return self.client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "code": code,
            "redirect_uri": redirect, "code_verifier": verifier})

    def connect(self, user_id):
        """(client id, tokens) of a connection this person approved."""
        client_id = self.register().get_json()["client_id"]
        answer = self.approve(user_id, client_id)
        code = parse_qs(urlsplit(answer.headers["Location"]).query)["code"][0]
        return client_id, self.exchange(client_id, code).get_json()

    def rpc(self, token, method, params=None, request_id=1):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if request_id is not None:
            body["id"] = request_id
        return self.client.post("/mcp", json=body, headers=headers)

    def tool(self, token, name, arguments=None):
        result = self.rpc(token, "tools/call", {"name": name, "arguments": arguments or {}}).get_json()["result"]
        text = result["content"][0]["text"]
        return (text if result.get("isError") else json.loads(text)), bool(result.get("isError"))

    def dump(self):
        with self.app.app_context():
            return "\n".join(get_db().iterdump())


class SignInTests(McpBase):
    def test_discovery_points_at_this_server(self):
        resource = self.client.get("/.well-known/oauth-protected-resource").get_json()
        self.assertEqual(resource["resource"], f"{HOST}/mcp")
        self.assertEqual(resource["authorization_servers"], [HOST])
        server = self.client.get("/.well-known/oauth-authorization-server").get_json()
        self.assertEqual(server["issuer"], HOST)
        self.assertEqual(server["registration_endpoint"], f"{HOST}/oauth/register")
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])

    def test_no_token_gets_a_401_that_says_where_to_sign_in(self):
        answer = self.rpc(None, "tools/list")
        self.assertEqual(answer.status_code, 401)
        self.assertIn(f'resource_metadata="{HOST}/.well-known/oauth-protected-resource"',
                      answer.headers["WWW-Authenticate"])
        self.assertEqual(self.rpc("wm_at_" + "x" * 43, "tools/list").status_code, 401)

    def test_a_session_or_another_token_is_not_a_credential(self):
        self.app.config["STATUS_TOKEN"] = "s" * 40
        self.login_user(self.admin)
        self.assertEqual(self.rpc(None, "tools/list").status_code, 401)
        self.assertEqual(self.rpc("s" * 40, "tools/list").status_code, 401)

    def test_only_known_redirect_addresses_register(self):
        self.assertEqual(self.register().status_code, 201)
        self.assertEqual(self.register("http://localhost:41234/callback").status_code, 201)
        self.assertEqual(self.register("http://127.0.0.1/callback").status_code, 201)
        for bad in ("https://evil.example/cb", "http://claude.ai/api/mcp/auth_callback",
                    "https://localhost:1/cb", "http://localhost.evil.example/cb", "http://user@localhost/cb"):
            self.assertEqual(self.register(bad).status_code, 400, bad)
        self.assertEqual(self.register(token_endpoint_auth_method="client_secret_post").status_code, 400)

    def test_an_extra_redirect_address_can_be_allowed(self):
        self.app.config["MCP_REDIRECT_ALLOWLIST"] = "https://tool.example/cb"
        self.assertEqual(self.register("https://tool.example/cb").status_code, 201)

    def test_signed_out_goes_to_sign_in_and_back(self):
        client_id = self.register().get_json()["client_id"]
        answer = self.client.get("/oauth/authorize", query_string=self.authorize_params(client_id))
        self.assertEqual(answer.status_code, 302)
        self.assertIn("/auth/login?next=/oauth/authorize?client_id", answer.headers["Location"])

    def test_the_approve_page_names_the_client_and_allows_its_redirect(self):
        client_id = self.register().get_json()["client_id"]
        self.login_user(self.owner)
        answer = self.client.get("/oauth/authorize", query_string=self.authorize_params(client_id))
        self.assertEqual(answer.status_code, 200)
        page = answer.get_data(as_text=True)
        self.assertIn("read-only", page)
        self.assertIn("claude.ai", page)
        self.assertIn("form-action 'self' https://claude.ai", answer.headers["Content-Security-Policy"])
        self.assertEqual(answer.headers["X-Frame-Options"], "DENY")

    def test_an_unknown_client_or_redirect_is_shown_not_redirected(self):
        self.login_user(self.owner)
        answer = self.client.get("/oauth/authorize", query_string=self.authorize_params("wmc_nope"))
        self.assertEqual(answer.status_code, 400)
        client_id = self.register().get_json()["client_id"]
        answer = self.client.get("/oauth/authorize", query_string=self.authorize_params(
            client_id, "http://localhost:1/callback"))
        self.assertEqual(answer.status_code, 400)
        self.assertNotIn("Location", answer.headers)

    def test_pkce_is_required(self):
        client_id = self.register().get_json()["client_id"]
        self.login_user(self.owner)
        answer = self.client.get("/oauth/authorize", query_string=self.authorize_params(
            client_id, code_challenge_method="plain"))
        self.assertEqual(answer.status_code, 302)
        self.assertIn("error=invalid_request", answer.headers["Location"])
        self.assertTrue(answer.headers["Location"].startswith(CLAUDE))

    def test_approving_needs_the_csrf_token(self):
        client_id = self.register().get_json()["client_id"]
        self.login_user(self.owner)
        self.csrf()
        answer = self.client.post("/oauth/authorize", data={**self.authorize_params(client_id),
                                                            "decision": "approve"})
        self.assertEqual(answer.status_code, 400)
        self.assertNotIn("wm_code", self.dump())

    def test_deny_sends_an_error_back(self):
        client_id = self.register().get_json()["client_id"]
        answer = self.approve(self.owner, client_id, decision="deny")
        query = parse_qs(urlsplit(answer.headers["Location"]).query)
        self.assertEqual(query["error"], ["access_denied"])
        self.assertEqual(query["state"], ["xyz"])
        self.assertNotIn("code", query)

    def test_connect_then_use_then_refresh(self):
        client_id = self.register().get_json()["client_id"]
        answer = self.approve(self.owner, client_id)
        query = parse_qs(urlsplit(answer.headers["Location"]).query)
        self.assertEqual(query["state"], ["xyz"])
        self.assertEqual(query["iss"], [HOST])
        tokens = self.exchange(client_id, query["code"][0]).get_json()
        self.assertEqual(tokens["token_type"], "Bearer")
        self.assertEqual(self.rpc(tokens["access_token"], "ping").get_json()["result"], {})
        fresh = self.client.post("/oauth/token", data={
            "grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]})
        self.assertEqual(fresh.status_code, 200)
        self.assertNotEqual(fresh.get_json()["refresh_token"], tokens["refresh_token"])
        self.assertEqual(self.rpc(fresh.get_json()["access_token"], "ping").status_code, 200)

    def test_only_hashes_are_stored(self):
        _client_id, tokens = self.connect(self.owner)
        stored = self.dump()
        self.assertNotIn(tokens["access_token"], stored)
        self.assertNotIn(tokens["refresh_token"], stored)

    def test_a_wrong_verifier_or_redirect_gets_nothing(self):
        client_id = self.register().get_json()["client_id"]
        code = parse_qs(urlsplit(self.approve(self.owner, client_id).headers["Location"]).query)["code"][0]
        self.assertEqual(self.exchange(client_id, code, verifier="w" * 50).status_code, 400)
        self.assertEqual(self.exchange(client_id, code, redirect="https://claude.com/api/mcp/auth_callback")
                         .status_code, 400)
        other = self.register().get_json()["client_id"]
        self.assertEqual(self.exchange(other, code).status_code, 400)

    def test_a_code_used_twice_takes_back_the_first_connection(self):
        client_id = self.register().get_json()["client_id"]
        code = parse_qs(urlsplit(self.approve(self.owner, client_id).headers["Location"]).query)["code"][0]
        tokens = self.exchange(client_id, code).get_json()
        self.assertEqual(self.exchange(client_id, code).status_code, 400)
        self.assertEqual(self.rpc(tokens["access_token"], "ping").status_code, 401)

    def test_an_old_refresh_token_stops_after_the_grace_time(self):
        client_id, tokens = self.connect(self.owner)
        refresh = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]}
        self.assertEqual(self.client.post("/oauth/token", data=refresh).status_code, 200)
        self.assertEqual(self.client.post("/oauth/token", data=refresh).status_code, 200)  # a lost answer, retried
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE mcp_tokens SET expires_at = expires_at - ? WHERE token_hash = ?",
                             (mcp_oauth.REFRESH_GRACE + 5, mcp_oauth._hash(tokens["refresh_token"])))
            database.commit()
        self.assertEqual(self.client.post("/oauth/token", data=refresh).status_code, 400)

    def test_an_expired_access_token_is_refused(self):
        _client_id, tokens = self.connect(self.owner)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE mcp_tokens SET expires_at = 1 WHERE kind = 'access'")
            database.commit()
        self.assertEqual(self.rpc(tokens["access_token"], "ping").status_code, 401)

    def test_a_disabled_account_is_cut_off_at_once(self):
        client_id, tokens = self.connect(self.owner)
        with self.app.app_context():
            database = get_db()
            database.execute("UPDATE users SET is_active = 0 WHERE id = ?", (self.owner,))
            database.commit()
        self.assertEqual(self.rpc(tokens["access_token"], "ping").status_code, 401)
        answer = self.client.post("/oauth/token", data={
            "grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]})
        self.assertEqual(answer.status_code, 400)

    def test_disconnecting_on_the_account_page(self):
        _client_id, tokens = self.connect(self.owner)
        self.login_user(self.owner)
        page = self.client.get("/account").get_data(as_text=True)
        self.assertIn("data-claude-connection", page)
        self.assertIn(f"{HOST}/mcp", page)
        with self.app.app_context():
            grant = get_db().execute("SELECT id FROM mcp_grants").fetchone()["id"]
        # Someone else can't disconnect it.
        self.login_user(self.other)
        self.assertEqual(self.client.post(f"/account/connections/{grant}/disconnect",
                                          data={"_csrf_token": self.csrf()}).status_code, 404)
        self.login_user(self.owner)
        answer = self.client.post(f"/account/connections/{grant}/disconnect", data={"_csrf_token": self.csrf()})
        self.assertEqual(answer.status_code, 303)
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(self.rpc(tokens["access_token"], "ping").status_code, 401)
        self.assertNotIn("data-claude-connection", self.dump())

    def test_connecting_is_in_the_activity_log_and_calls_are_not(self):
        _client_id, tokens = self.connect(self.owner)
        self.tool(tokens["access_token"], "get_overview")
        with self.app.app_context():
            actions = [row["action"] for row in get_db().execute("SELECT action FROM activity").fetchall()]
        self.assertEqual(actions, ["Connected Claude"])

    def test_switched_off_everything_is_404(self):
        _client_id, tokens = self.connect(self.owner)
        self.app.config["MCP_ENABLED"] = False
        self.assertEqual(self.rpc(tokens["access_token"], "ping").status_code, 404)
        self.assertEqual(self.client.get("/.well-known/oauth-authorization-server").status_code, 404)
        self.assertEqual(self.register().status_code, 404)
        self.login_user(self.owner)
        self.assertNotIn('id="claude"', self.client.get("/account").get_data(as_text=True))


class ProtocolTests(McpBase):
    def setUp(self):
        super().setUp()
        _client_id, tokens = self.connect(self.owner)
        self.token = tokens["access_token"]

    def test_initialize_and_tool_list(self):
        answer = self.rpc(self.token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}).get_json()
        self.assertEqual(answer["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(answer["result"]["serverInfo"]["name"], "webmanager")
        self.assertIn("tools", answer["result"]["capabilities"])
        unknown = self.rpc(self.token, "initialize", {"protocolVersion": "1999-01-01"}).get_json()
        self.assertEqual(unknown["result"]["protocolVersion"], mcp.PROTOCOL_VERSIONS[0])
        tools = self.rpc(self.token, "tools/list").get_json()["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {name for name, *_rest in mcp.TOOLS})
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"], tool["name"])
            self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_notifications_get_no_answer(self):
        answer = self.rpc(self.token, "notifications/initialized", request_id=None)
        self.assertEqual(answer.status_code, 202)
        self.assertEqual(answer.get_data(), b"")

    def test_bad_messages(self):
        headers = {"Authorization": f"Bearer {self.token}"}
        self.assertEqual(self.client.post("/mcp", data="{nope", headers={**headers, "Content-Type": "application/json"})
                         .get_json()["error"]["code"], -32700)
        self.assertEqual(self.client.post("/mcp", json=[{"jsonrpc": "2.0"}], headers=headers)
                         .get_json()["error"]["code"], -32600)
        self.assertEqual(self.rpc(self.token, "resources/list").get_json()["error"]["code"], -32601)
        self.assertEqual(self.client.get("/mcp", headers=headers).status_code, 405)

    def test_unknown_tool_and_bad_arguments_are_tool_errors(self):
        self.assertEqual(self.tool(self.token, "delete_everything"), ("Unknown tool: delete_everything", True))
        self.assertTrue(self.tool(self.token, "get_site")[1])
        self.assertTrue(self.tool(self.token, "get_site", {"site_id": "one"})[1])
        self.assertTrue(self.tool(self.token, "list_sites", {"limit": 5000})[1])
        self.assertTrue(self.tool(self.token, "list_sites", {"nope": 1})[1])

    def test_too_many_calls_are_slowed_down(self):
        self.app.extensions.setdefault("mcp_limits", {})["mcp"] = mcp_oauth._Limiter(2)
        self.assertEqual(self.rpc(self.token, "ping").status_code, 200)
        self.assertEqual(self.rpc(self.token, "ping").status_code, 200)
        self.assertEqual(self.rpc(self.token, "ping").status_code, 429)


class ToolTests(McpBase):
    def token_for(self, user_id):
        return self.connect(user_id)[1]["access_token"]

    def test_the_owner_sees_their_site(self):
        token = self.token_for(self.owner)
        overview, failed = self.tool(token, "get_overview")
        self.assertFalse(failed)
        self.assertEqual(overview["sites"]["total"], 1)
        self.assertEqual(overview["sites"]["yours"], 1)
        self.assertFalse(overview["signed_in_as"]["super_admin"])
        self.assertNotIn("server", overview)
        sites, _ = self.tool(token, "list_sites")
        self.assertEqual([site["id"] for site in sites["items"]], [self.site])
        site, failed = self.tool(token, "get_site", {"site_id": self.site})
        self.assertFalse(failed)
        self.assertEqual(site["name"], "Demo")
        self.assertTrue(site["yours"])

    def test_someone_else_sees_nothing_of_it(self):
        token = self.token_for(self.other)
        self.assertEqual(self.tool(token, "get_overview")[0]["sites"]["total"], 0)
        self.assertEqual(self.tool(token, "list_sites")[0]["items"], [])
        text, failed = self.tool(token, "get_site", {"site_id": self.site})
        self.assertTrue(failed)
        self.assertNotIn("Demo", text)

    def test_a_shared_site_shows_up(self):
        with self.app.app_context():
            database = get_db()
            database.execute("INSERT INTO site_shares (site_id, user_id, role) VALUES (?, ?, 'viewer')",
                             (self.site, self.other))
            database.commit()
        sites, _ = self.tool(self.token_for(self.other), "list_sites")
        self.assertEqual([(site["id"], site["yours"]) for site in sites["items"]], [(self.site, False)])

    def test_the_server_is_for_super_admins_only(self):
        token = self.token_for(self.owner)
        for name in ("get_server", "get_health", "list_backups"):
            text, failed = self.tool(token, name)
            self.assertTrue(failed, name)
            self.assertIn("super admin", text)
        admin = self.token_for(self.admin)
        server, failed = self.tool(admin, "get_server")
        self.assertFalse(failed)
        self.assertEqual(server["server"]["role"], "primary")
        self.assertNotIn("sites", server)
        self.assertIn("server", self.tool(admin, "get_overview")[0])
        self.assertFalse(self.tool(admin, "get_health")[1])
        backups, failed = self.tool(admin, "list_backups")
        self.assertFalse(failed)
        self.assertEqual(backups["items"], [])
        self.assertEqual(self.tool(admin, "list_sites")[0]["total"], 1)

    def test_activity_is_your_own_unless_super_admin(self):
        owner, admin = self.token_for(self.owner), self.token_for(self.admin)
        mine, _ = self.tool(owner, "list_activity")
        self.assertEqual([entry["what"] for entry in mine["items"]], ["Connected Claude"])
        everyone, _ = self.tool(admin, "list_activity")
        self.assertEqual(len(everyone["items"]), 2)
        self.assertEqual(len(self.tool(admin, "list_activity", {"limit": 1})[0]["items"]), 1)

    def test_nothing_secret_comes_out(self):
        admin = self.token_for(self.admin)
        said = ""
        for name, args in (("get_overview", {}), ("list_sites", {}), ("get_site", {"site_id": self.site}),
                           ("get_server", {}), ("get_health", {}), ("list_backups", {}), ("list_activity", {})):
            result = self.rpc(admin, "tools/call", {"name": name, "arguments": args})
            said += result.get_data(as_text=True)
        for secret in ("app-env-secret-value", "hunter2", "letmein", "git.example.com", "test-secret",
                       "test-client-secret", self.temp_directory.name, admin):
            self.assertNotIn(secret, said)

    def test_tools_change_nothing(self):
        admin = self.token_for(self.admin)
        before = self.dump()
        for name, args in (("get_overview", {}), ("list_sites", {}), ("get_site", {"site_id": self.site}),
                           ("get_server", {}), ("get_health", {}), ("list_backups", {}), ("list_activity", {})):
            self.tool(admin, name, args)
        self.assertEqual(self.dump(), before)


if __name__ == "__main__":
    unittest.main()
