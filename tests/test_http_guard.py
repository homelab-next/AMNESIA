import http.client
import json
import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from brain_surgery.cli import build_parser, main
from brain_surgery.server import make_server as make_router_server
from brain_surgery.targets import AnthropicTarget, OpenAICompatTarget, TargetUnavailable
from brain_surgery.webapp.server import make_server as make_web_server
from test_webapp import ctx  # noqa: F401 - fixture

PUBLIC = "memory.example.org"
JSON = {"Content-Type": "application/json"}


@contextmanager
def serving(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


class Spy:
    """Stands in for the router: counts what a request reached."""
    def __init__(self):
        self.calls = 0

    def decide(self, *a, **k):
        self.calls += 1
        return self

    dispatch = decide

    def to_dict(self):
        return {}


@pytest.fixture(params=["web", "router"])
def server(request, monkeypatch):
    """(make(**kwargs), path of a POST, count of POSTs that got through)."""
    if request.param == "web":
        ctx = request.getfixturevalue("ctx")
        calls = []
        monkeypatch.setattr(ctx, "rescan", lambda: calls.append(1) or {})
        return lambda **k: make_web_server(ctx, port=0, **k), "/api/rescan", lambda: len(calls)
    spy = Spy()
    return lambda **k: make_router_server(spy, port=0, **k), "/v1/dispatch", lambda: spy.calls


def ask(port, method, path, headers, address="127.0.0.1"):
    c = http.client.HTTPConnection(address, port, timeout=5)
    c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    body = b'{"text": "x"}' if method == "POST" else b""
    for name, value in headers:
        c.putheader(name, value.format(port=port))
    c.putheader("Content-Length", str(len(body)))
    c.endheaders(body)
    r = c.getresponse()
    text = r.read().decode()
    c.close()
    return r.status, text


def pairs(headers):
    return list(headers.items()) if isinstance(headers, dict) else headers


OWN = {"Host": "127.0.0.1:{port}", **JSON}

REFUSED = {
    "no host": (421, JSON),
    "foreign host": (421, {**JSON, "Host": "evil.example"}),
    "host with user": (421, {**JSON, "Host": "evil.example@127.0.0.1"}),
    "two hosts": (421, [("Host", "127.0.0.1"), ("Host", "evil.example"), *JSON.items()]),
    "text/plain": (415, {**OWN, "Content-Type": "text/plain"}),
    "no content type": (415, {"Host": "localhost"}),
    "foreign origin": (403, {**OWN, "Origin": "https://evil.example"}),
    "null origin": (403, {**OWN, "Origin": "null"}),
    "other port": (403, {**OWN, "Origin": "http://127.0.0.1:1"}),
    "other local name": (403, {**OWN, "Origin": "http://localhost:{port}"}),
    "two origins": (403, [*OWN.items(), ("Origin", "http://127.0.0.1:{port}"), ("Origin", "https://evil.example")]),
    "cross-site": (403, {**OWN, "Sec-Fetch-Site": "cross-site"}),
    "same-site, no origin": (403, {**OWN, "Sec-Fetch-Site": "same-site"}),
    "same-site, listed other host": (403, {**OWN, "Sec-Fetch-Site": "same-site", "Origin": f"https://{PUBLIC}"}),
}

ALLOWED = {
    "curl": OWN,
    "default port written one way": {**JSON, "Host": "127.0.0.1", "Origin": "http://127.0.0.1:80"},
    "localhost, charset": {"Host": "localhost:{port}", "Content-Type": "application/json; charset=utf-8"},
    "ipv6": {**JSON, "Host": "[::1]:9", "Origin": "http://[::1]:9"},
    "own page": {**OWN, "Origin": "http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"},
    "proxy keeps Host": {**JSON, "Host": PUBLIC, "Origin": f"https://{PUBLIC}", "Sec-Fetch-Site": "same-origin"},
    "proxy keeps Host and port": {**JSON, "Host": f"{PUBLIC}:443", "Origin": f"https://{PUBLIC}"},
    "proxy replaces Host": {**OWN, "Origin": f"https://{PUBLIC}", "Sec-Fetch-Site": "same-origin"},
}


@pytest.mark.parametrize("case", REFUSED)
def test_refused_post(server, case):
    make, path, reached = server
    status, headers = REFUSED[case]
    with serving(make(allowed_hosts=[PUBLIC])) as port:
        got, text = ask(port, "POST", path, pairs(headers))
    assert (got, reached()) == (status, 0)
    assert json.loads(text)["error"]


@pytest.mark.parametrize("case", ALLOWED)
def test_allowed_post(server, case):
    make, path, reached = server
    with serving(make(allowed_hosts=[PUBLIC])) as port:
        got, _ = ask(port, "POST", path, pairs(ALLOWED[case]))
    assert (got, reached()) == (200, 1)


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_foreign_host_cannot_read(server, method):
    make, path, _ = server
    with serving(make()) as port:
        got, text = ask(port, method, "/api/tree", [("Host", "evil.example")])
    assert got == 421
    assert ("--allow-host" in text) == (method == "GET")


def test_the_bound_address_counts(server):
    make, path, reached = server
    with serving(make(host="127.0.0.2")) as port:
        got, _ = ask(port, "POST", path, pairs({**JSON, "Host": "127.0.0.2:{port}"}), "127.0.0.2")
    assert (got, reached()) == (200, 1)


def test_allow_host_option():
    for argv in (["serve", "--config", "c"], ["memory", "--config", "c", "web"]):
        args = build_parser().parse_args([*argv, "--allow-host", "a.example", "--allow-host", "b.example"])
        assert args.allow_host == ["a.example", "b.example"]
    with pytest.raises(ValueError):
        make_router_server(Spy(), port=0, allowed_hosts=["http://a.example"])


def test_redirect_does_not_carry_the_key(monkeypatch):
    seen = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices": [{"message": {"content": "hi"}}]}')

        def log_message(self, *a):
            pass

    monkeypatch.setenv("TEST_KEY", "invented")
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)) as other:

        class Redirects(Elsewhere):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{other}/")
                self.end_headers()

        with serving(ThreadingHTTPServer(("127.0.0.1", 0), Redirects)) as port:
            target = OpenAICompatTarget("t", f"http://127.0.0.1:{port}/v1", "m", api_key_env="TEST_KEY")
            with pytest.raises(TargetUnavailable, match="HTTP 302"):
                target.complete("x")
    assert seen == []


def test_reads_need_no_content_type(ctx):  # noqa: F811
    with serving(make_web_server(ctx, port=0)) as port:
        got, _ = ask(port, "GET", "/api/overview", [("Host", f"localhost:{port}")])
    assert got == 200


def test_listed_ipv6_without_brackets(server):
    make, path, reached = server
    with serving(make(allowed_hosts=["2001:db8::1"])) as port:
        got, _ = ask(port, "POST", path, pairs({**JSON, "Host": "[2001:db8::1]:8443"}))
    assert (got, reached()) == (200, 1)


def test_refused_head_has_no_body(server):
    make, _, _ = server
    with serving(make()) as port, socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(b"HEAD / HTTP/1.1\r\nHost: evil.example\r\n\r\n")
        got = b"".join(iter(lambda: sock.recv(4096), b""))
    assert got.startswith(b"HTTP/1.0 421") and got.endswith(b"\r\n\r\n")


@pytest.mark.parametrize("argv,module", [(["serve", "--config", "c"], "server"),
                                         (["memory", "--config", "c", "web"], "webapp.server")])
def test_the_command_hands_the_names_on(monkeypatch, argv, module):
    seen = {}

    class Stops:
        server_address = ("127.0.0.1", 0)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def make(*a, **k):
        seen.update(k)
        return Stops()

    monkeypatch.setattr(f"brain_surgery.{module}.make_server", make)
    monkeypatch.setattr("brain_surgery.cli.Router.from_config", lambda path: None)
    monkeypatch.setattr("brain_surgery.memory.cli.load_memory_config", lambda path: None)
    monkeypatch.setattr("brain_surgery.webapp.api.WebContext", lambda cfg, **k: None)
    assert main([*argv, "--allow-host", PUBLIC]) == 0
    assert seen == {"allowed_hosts": [PUBLIC]}


def answer(port, method, path, headers=()):
    """(status, headers) of one request; a Host header only if given."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for name, value in pairs(dict(headers)):
        c.putheader(name, value.format(port=port))
    c.endheaders()
    r = c.getresponse()
    r.read()
    c.close()
    return r.status, r.headers


HOME = {"Host": "127.0.0.1:{port}"}


@pytest.mark.parametrize("method,headers,status", [
    ("GET", HOME, None), ("GET", {"Host": "evil.example"}, 421), ("GET", {}, None),
    ("PUT", {**HOME, **JSON}, 501), ("POST", HOME, 415),
])
def test_no_answer_may_be_framed(server, method, headers, status):
    make, _, _ = server
    with serving(make()) as port:
        for path in ("/", "/nothing-here"):
            got, sent = answer(port, method, path, headers)
            assert status is None or got == status
            assert sent.get_all("X-Frame-Options") == ["DENY"]
            assert sent.get_all("Content-Security-Policy") == ["frame-ancestors 'none'"]


@pytest.mark.parametrize("method", ["PUT", "DELETE", "OPTIONS"])
def test_other_methods_from_a_foreign_page(server, method):
    make, path, _ = server
    with serving(make()) as port:
        got, _ = answer(port, method, path, {**HOME, **JSON, "Origin": "https://evil.example"})
    assert got == 403


def test_https_default_port_of_a_name_that_is_not_listed(server):
    make, path, reached = server
    with serving(make()) as port:
        got, _ = ask(port, "POST", path, pairs({**JSON, "Host": "127.0.0.1:443", "Origin": "https://127.0.0.1"}))
    assert (got, reached()) == (200, 1)


@pytest.fixture
def bound_anywhere(monkeypatch):
    """make_server(host=NAME) without NAME having to resolve: the socket is on loopback."""
    for module in ("brain_surgery.server", "brain_surgery.webapp.server"):
        monkeypatch.setattr(f"{module}.ThreadingHTTPServer",
                            lambda address, handler: ThreadingHTTPServer(("127.0.0.1", address[1]), handler))


def test_the_bound_name_counts(server, bound_anywhere):
    make, path, reached = server
    with serving(make(host="review.example")) as port:
        host = {**JSON, "Host": "review.example:{port}"}
        own, _ = ask(port, "POST", path, pairs({**host, "Origin": "http://review.example:{port}"}))
        # the bound name is not a listed one: another port of it is another origin
        other, _ = ask(port, "POST", path, pairs({**host, "Origin": "http://review.example:1"}))
    assert (own, other, reached()) == (200, 403, 1)


@pytest.mark.parametrize("bind,host", [("0.0.0.0", "0.0.0.0"), ("::", "[::]")])
def test_every_interface_is_not_a_name(server, bound_anywhere, bind, host):
    make, path, _ = server
    with serving(make(host=bind)) as port:
        got, _ = ask(port, "POST", path, pairs({**JSON, "Host": host}))
    assert got == 421


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_another_site_reads_only_the_page(ctx, monkeypatch, method, site):  # noqa: F811
    built = []
    monkeypatch.setattr(ctx, "roots", lambda *a: built.append(1) or {})
    monkeypatch.setattr(ctx, "trace", lambda *a: built.append(1) or {})
    sent = {**HOME, "Sec-Fetch-Site": site}
    with serving(make_web_server(ctx, port=0)) as port:
        data = [answer(port, method, p, sent)[0] for p in ("/api/roots", "/api/trace?id=x", "/api/overview")]
        page = [answer(port, method, p, sent)[0] for p in ("/", "/app.js", "/style.css")]
    assert (data, page, built) == ([403] * 3, [200] * 3, [])


@pytest.mark.parametrize("site", ["same-origin", "none"])
def test_allowed_get_and_head(ctx, site):  # noqa: F811
    with serving(make_web_server(ctx, port=0)) as port:
        for method in ("GET", "HEAD"):
            assert answer(port, method, "/api/overview", {**HOME, "Sec-Fetch-Site": site})[0] == 200


def test_health_check(monkeypatch):
    with serving(make_router_server(Router(), port=0)) as port:
        for method in ("GET", "HEAD"):
            assert answer(port, method, "/healthz")[0] == 200
            assert answer(port, method, "/healthz", HOME)[0] == 200
            assert answer(port, method, "/other")[0] == 421
            assert answer(port, method, "/healthz", {"Host": "evil.example"})[0] == 421
            assert answer(port, method, "/healthz", {**HOME, "Sec-Fetch-Site": "cross-site"})[0] == 403
        assert answer(port, "POST", "/healthz", JSON)[0] == 421


class Router:
    targets: dict = {}

    class spec:
        id = "invented"


def test_a_proxy_set_later_still_counts(monkeypatch):
    seen = []

    class Proxy(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices": [{"message": {"content": "hi"}}]}')

        def log_message(self, *a):
            pass

    for name in ("no_proxy", "NO_PROXY", "HTTP_PROXY"):
        monkeypatch.delenv(name, raising=False)
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), Proxy)) as port:
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{port}")
        OpenAICompatTarget("t", "http://model.invalid/v1", "m").complete("x")
    assert seen == ["http://model.invalid/v1/chat/completions"]


@pytest.mark.parametrize("key_env", ["TEST_KEY", None])
def test_the_anthropic_client_does_not_follow_a_redirect(monkeypatch, key_env):
    seen = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(500)
            self.end_headers()

        def log_message(self, *a):
            pass

    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key_env or "ANTHROPIC_API_KEY", "invented")
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)) as other:

        class Redirects(Elsewhere):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(307)     # a 307 keeps the method and the body
                self.send_header("Location", f"http://localhost:{other}/v1/messages")
                self.end_headers()

        with serving(ThreadingHTTPServer(("127.0.0.1", 0), Redirects)) as port:
            monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{port}")
            target = AnthropicTarget("t", "invented-model", api_key_env=key_env,
                                     params={"extra_headers": {"X-Invented": "1"}})
            with pytest.raises(TargetUnavailable, match="HTTP 307"):
                target.complete("x")
    assert seen == []
