"""Parallel requests share one SQLite connection per database: every answer must be its own."""
import http.client
import json
import shutil
import socket
import subprocess
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib import resources

import pytest

from brain_surgery.holds import HoldQueue
from brain_surgery.webapp import server as web
from test_webapp import ctx  # noqa: F401 - fixture

WORKERS = 8


@contextmanager
def serving(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def call(port, method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        c.request(method, path, body, {"Content-Type": "application/json"} if body else {})
        r = c.getresponse()
        return r.status, json.loads(r.read())
    except (OSError, http.client.HTTPException) as exc:
        return type(exc).__name__, None
    finally:
        c.close()


def together(job, items):
    """job(item) for every item, WORKERS at a time, the first ones released at once."""
    barrier = threading.Barrier(WORKERS, timeout=20)
    first = threading.local()

    def run(item):
        if not getattr(first, "done", False):
            first.done = True
            barrier.wait()
        return job(item)

    with ThreadPoolExecutor(WORKERS) as pool:
        return list(pool.map(run, items, timeout=90))


def test_parallel_reads_each_get_their_own_answer(ctx):  # noqa: F811
    ids = [i for g in ctx.groups()["flagged"] for i in g["block_ids"]]
    paths = sorted({ctx.block(i)["path"] for i in ids})
    asks = [("block", i) for i in ids] * 30 + [("file", p) for p in paths] * 5 + [("trace", i) for i in ids] * 3

    def one(ask):
        kind, value = ask
        key = "path" if kind == "file" else "id"
        status, got = call(port, "GET", f"/api/{kind}?{key}=" + urllib.parse.quote(value, safe=""))
        if status != 200:
            return f"{kind}: {status}"
        own = all(b["path"] == value for b in got["blocks"]) if kind == "file" else got["id"] == value
        return "ok" if own else f"{kind}: another item"

    with serving(web.make_server(ctx, port=0)) as port:
        results = together(one, asks)
    assert [r for r in results if r != "ok"] == []


def test_parallel_adds_each_get_their_own_hold_id(tmp_path):
    queue = HoldQueue(tmp_path / "holds.db")

    def add(n):
        try:
            return n, queue.add("prompt", "r", {"n": n})
        except Exception as exc:  # noqa: BLE001 - reported below
            return n, repr(exc)

    results = together(add, range(4000))
    wrong = [(n, got) for n, got in results if not isinstance(got, int) or queue.get(got).payload["n"] != n]
    assert wrong[:5] == []


def test_excise_waits_until_an_earlier_read_is_sent(ctx, monkeypatch):  # noqa: F811
    bid = ctx.groups()["flagged"][0]["block_ids"][0]
    hold = ctx.do_quarantine([bid], "test")["held"][0]["hold_id"]
    sending, go, excised = threading.Event(), threading.Event(), threading.Event()
    real_excise = ctx.do_excise

    def seen_excise(*a):
        excised.set()
        return real_excise(*a)

    monkeypatch.setattr(ctx, "do_excise", seen_excise)
    srv = web.make_server(ctx, port=0)
    real_send = srv.RequestHandlerClass._send

    def slow_send(handler, *a):          # the read is done, its answer not yet out
        if handler.command == "GET":
            sending.set()
            go.wait(20)
        real_send(handler, *a)

    monkeypatch.setattr(srv.RequestHandlerClass, "_send", slow_send)
    with serving(srv) as port, ThreadPoolExecutor(2) as pool:
        read = pool.submit(call, port, "GET", f"/api/hold?id={hold}")
        assert sending.wait(20)
        gone = pool.submit(call, port, "POST", "/api/excise", json.dumps({"hold_id": hold}))
        assert not excised.wait(1)          # bounded: without the lock it is set at once
        go.set()
        assert read.result(20)[0] == 200 and gone.result(20)[0] == 200
    assert excised.is_set()


@pytest.mark.parametrize("which", ["excised", "scrubbed release", "watchlist only", "index rebuilt"])
def test_nothing_of_an_excised_hold_is_screened(ctx, monkeypatch, which):  # noqa: F811
    group = next(g for g in ctx.groups()["flagged"] if len(g["block_ids"]) >= 3)
    first, second, later = group["block_ids"][:3]
    one, two = [h["hold_id"] for h in ctx.do_quarantine([first, second], "test")["held"]]
    if which == "scrubbed release":
        ctx.do_release(two)
    ctx.do_excise(one)
    hold = {"excised": one, "scrubbed release": two, "index rebuilt": one}.get(which)
    if which == "watchlist only":       # a live copy quarantined after the excise still has its text
        hold = ctx.do_quarantine([later], "test")["held"][0]["hold_id"]
    if which == "index rebuilt":        # the watchlist is gone, the hold still says so
        ctx.index.db.execute("DELETE FROM watchlist")
    seen = []
    monkeypatch.setattr("brain_surgery.memory.screen.screen_one", lambda *a, **k: seen.append(a) or {})
    with serving(web.make_server(ctx, port=0)) as port:
        status, got = call(port, "POST", "/api/rescreen", json.dumps({"hold_id": hold, "replacement": "as typed before"}))
    assert (status, got, seen) == (409, {"error": f"hold {hold} is already excised"}, [])


def test_a_slow_sender_holds_nobody_up(ctx):  # noqa: F811
    with serving(web.make_server(ctx, port=0)) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=20) as sock:
            sock.sendall(b"POST /api/rescan HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                         b"Content-Length: 2\r\n\r\n")          # and no body yet
            assert call(port, "GET", "/api/overview")[0] == 200
            sock.sendall(b"{}")
            assert sock.recv(64).startswith(b"HTTP/1.0 200")


def test_a_client_that_stops_reading_is_dropped(ctx, monkeypatch):  # noqa: F811
    monkeypatch.setattr(web, "SOCKET_TIMEOUT", 1)
    sending = threading.Event()

    def huge():
        sending.set()
        return {"x": "y" * 50_000_000}

    monkeypatch.setattr(ctx, "tree", huge)
    with serving(web.make_server(ctx, port=0)) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=20) as sock:
            sock.sendall(b"GET /api/tree HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")          # never read
            assert sending.wait(20)
            assert call(port, "GET", "/api/overview")[0] == 200


PAGE = r"""
const vm = require("vm"), fs = require("fs");
const shown = [];
const node = () => new Proxy({ classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, style: {},
  dataset: {}, children: [], append() {}, replaceChildren() { shown.push("drawn"); }, setAttribute() {},
  addEventListener() {}, querySelectorAll: () => [] }, {});
const toast = node();
let answer = null;
const context = vm.createContext({
  document: { querySelector: s => s === "#toast" ? toast : node(), createElement: node, createTextNode: node,
              documentElement: node() },
  window: { addEventListener() {} }, localStorage: { getItem: () => null }, setTimeout: () => 0, clearTimeout() {},
  fetch: async () => { if (!answer) throw new Error("boot"); return { ok: true, json: async () => answer }; },
});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
const run = code => vm.runInContext(code, context);
(async () => {
  await new Promise(setImmediate);
  const block = (id, path) => ({ id, path, hash: "h", text: "t", start_line: 1, end_line: 1 });
  const trace = id => ({ id, root: { kind: "user" }, steps: [] });
  const cases = [
    ["block", 'pickGroup(["a"], "x")', block("a", "p"), block("b", "p")],
    ["file", 'openFile("p")', { blocks: [block("a", "p")] }, { blocks: [block("a", "q")] }],
    ["trace", 'showTrace("a")', trace("a"), trace("b")],
    ["hold", "openReword(1)", { id: 1, payload: {} }, { id: 2, payload: {} }],
  ];
  const out = {};
  for (const [name, code, own, other] of cases) {
    out[name] = [];
    for (const given of [own, other]) {
      run("state.selection.clear(); state.file = null; state.blocks = []");
      answer = given; shown.length = 0; toast.textContent = ""; toast.className = "";
      await run(code);
      const took = run("state.selection.size > 0 || state.file !== null") || (name !== "block" && shown.length > 0);
      out[name].push([Boolean(took), toast.className.includes("err")]);
    }
  }
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node to run the page's script")
def test_the_page_shows_no_answer_about_another_item():
    script = resources.files("brain_surgery.webapp").joinpath("static", "app.js")
    done = subprocess.run(["node", "-e", PAGE, str(script)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    # per answer: [something of it was taken in, an error line was shown]
    assert json.loads(done.stdout) == {k: [[True, False], [False, True]] for k in ("block", "file", "trace", "hold")}


EXCISE_PAGE = r"""
const vm = require("vm"), fs = require("fs");
const node = () => new Proxy({ classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, style: {},
  dataset: {}, children: [], append() {}, replaceChildren() {}, setAttribute() {}, addEventListener() {},
  querySelectorAll: () => [] }, {});
const detail = node();
detail.replaceChildren = (...kids) => { detail.children = kids; };
const context = vm.createContext({
  document: { querySelector: s => s === "#detail" ? detail : node(), createElement: node, createTextNode: node,
              documentElement: node() },
  window: { addEventListener() {} }, localStorage: { getItem: () => null }, setTimeout: () => 0, clearTimeout() {},
  confirm: () => true, opened: [],
  fetch: async (url, opts) => { if (!opts) throw new Error("boot"); return { ok: true, json: async () => ({ hash: "a".repeat(64) }) }; },
});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
const run = code => vm.runInContext(code, context);
(async () => {
  await new Promise(setImmediate);
  run("refreshAll = async () => {}; loadHolds = async () => {}; openFile = async p => { opened.push(p); }");
  const out = [];
  for (const kind of ["release", "excise"]) {
    context.opened.length = 0;
    detail.children = ["textarea with the text"];
    run(`state.file = { path: "p" }; state.blocks = [{ text: "t" }]; state.selection.clear();
         for (const id of ["f:aaaaaaaaaaaa:0", "g:aaaaaaaaaaaa:0", "f:bbbbbbbbbbbb:0"]) state.selection.set(id, { id })`);
    await run(`holdAction("${kind}", 1)`);
    out.push([detail.children.length, run("[...state.selection.keys()].length"), run("state.blocks.length"), [...context.opened]]);
  }
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node to run the page's script")
def test_the_page_keeps_nothing_of_an_excised_item():
    script = resources.files("brain_surgery.webapp").joinpath("static", "app.js")
    done = subprocess.run(["node", "-e", EXCISE_PAGE, str(script)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    # after a release, then after an excise: [items in the detail view, in the tray, file blocks kept, file read again]
    assert json.loads(done.stdout) == [[1, 3, 1, ["p"]], [0, 1, 0, ["p"]]]
