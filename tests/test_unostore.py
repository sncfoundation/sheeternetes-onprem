"""The uno: backend, on an in-memory stand-in for a document open in LibreOffice Calc.

The point of the backend is that two writers share one workbook without losing each
other's updates: the person typing in Calc and the apiserver. These tests interleave
the two the way they interleave in a pod, and include the negative control: without the
snapshot taken at load, the same interleaving overwrites the person's edit."""
import importlib, os, sys, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pytest
import unostore


class FakeDocument:
    """What UnoDocument offers, over plain lists. `typed` records cells set by a person."""
    def __init__(self, sheets):
        self.sheets = {n: [list(r) for r in rows] for n, rows in sheets.items()}
        self.writes = []
        self.locked = 0
    def names(self): return list(self.sheets)
    def read(self, name): return unostore.trim(unostore.matrix(self.sheets[name]))
    def add(self, name): self.sheets[name] = []
    def write(self, name, cells):
        assert self.locked, "cells are written between lockControllers and unlockControllers"
        rows = self.sheets[name]
        for r, c, v in cells:
            while len(rows) <= r: rows.append([])
            while len(rows[r]) <= c: rows[r].append("")
            rows[r][c] = v
            self.writes.append((name, r, c, v))
    def type(self, name, r, c, v):            # the person, in Calc
        self.write_unlocked(name, r, c, v)
    def write_unlocked(self, name, r, c, v):
        self.locked += 1
        try: self.write(name, [(r, c, v)])
        finally: self.locked -= 1
    def lock(self): self.locked += 1
    def unlock(self): self.locked -= 1
    def cell(self, name, r, c):
        rows = self.sheets[name]
        return rows[r][c] if r < len(rows) and c < len(rows[r]) else ""


def test_normalize_matches_calc_and_openpyxl():
    assert unostore.normalize(3.0) == 3 and isinstance(unostore.normalize(3.0), int)
    assert unostore.normalize(2.5) == 2.5
    assert unostore.normalize(None) == ""
    assert unostore.normalize(True) == "TRUE" and unostore.normalize(False) == "FALSE"
    assert unostore.normalize("nginx") == "nginx"


def test_diff_lists_only_changed_cells():
    old = [["name", "replicas"], ["web", 3], ["db", 1]]
    new = [["name", "replicas"], ["web", 4]]
    assert unostore.diff(old, new) == [(1, 1, 4), (2, 0, ""), (2, 1, "")]
    assert unostore.diff(old, old) == []


def test_a_cell_typed_in_calc_survives_an_apiserver_write():
    doc = FakeDocument({"Deployments": [["name", "replicas"], ["web", 3.0]],
                        "Pods": [["name", "node"]]})
    wb = unostore.load_from(doc)                 # the apiserver reads at the start of a request
    doc.type("Deployments", 1, 1, 5.0)           # ...the person types 5 while it schedules...
    wb["Pods"].append(["web-1", "a"])            # ...the apiserver adds a Pods row
    n = unostore.save_to(doc, wb)
    assert n == 2                                # two cells of the new row, nothing else
    assert doc.cell("Deployments", 1, 1) == 5.0  # the person's edit is still there
    assert doc.sheets["Pods"][1] == ["web-1", "a"]


def test_negative_control_without_the_snapshot_the_edit_is_lost():
    doc = FakeDocument({"Deployments": [["name", "replicas"], ["web", 3.0]], "Pods": [["name", "node"]]})
    wb = unostore.load_from(doc)
    doc.type("Deployments", 1, 1, 5.0)
    del wb._sk_snapshot                          # compare with the document as it is now, i.e.
    wb["Pods"].append(["web-1", "a"])            # write the whole workbook back, as a file save does
    unostore.save_to(doc, wb)
    assert doc.cell("Deployments", 1, 1) == 3    # the stale 3 overwrote the person's 5


def test_new_tab_is_created_in_the_document():
    doc = FakeDocument({"Pods": [["name"]]})
    wb = unostore.load_from(doc)
    wb.create_sheet("Events").append(["ts", "kind"])
    unostore.save_to(doc, wb)
    assert doc.sheets["Events"] == [["ts", "kind"]]


class FakeLive:
    def __init__(self, doc): self.doc, self.lock = doc, threading.RLock()
    def document(self): return self.doc


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBOOK", "uno:" + str(tmp_path / "cluster.ods"))
    monkeypatch.setenv("TOKEN", "t")
    import apiserver; importlib.reload(apiserver)
    # an empty document open in Calc: the apiserver lays out its tabs in it
    doc = FakeDocument({"Sheet1": []})
    monkeypatch.setattr(unostore, "_live", lambda workbook: FakeLive(doc))
    apiserver._wb()
    return apiserver, doc


def test_the_cluster_follows_a_replicas_cell_typed_in_calc(api):
    apiserver, doc = api
    assert doc.sheets["Deployments"][0][:3] == ["name", "image", "replicas"]
    apiserver.upsert_deployment({"name": "web", "image": "nginx", "replicas": 2})
    out = apiserver.heartbeat("a", "10.0.0.1", 4000, 8192, [])
    assert sorted(p["name"] for p in out["pods"]) == ["web-1", "web-2"]
    pods = [r[0] for r in doc.sheets["Pods"][1:] if r and r[0]]
    assert pods == ["web-1", "web-2"]                       # the rows are in Calc
    col = apiserver.TABS["Deployments"].index("replicas")
    doc.type("Deployments", 1, col, 4.0)                    # Calc stores a typed 4 as 4.0
    out = apiserver.heartbeat("a", "10.0.0.1", 4000, 8192, [{"name": p, "phase": "Running"} for p in pods])
    assert sorted(p["name"] for p in out["pods"] if p["desired"] == "Running") == ["web-1", "web-2", "web-3", "web-4"]
    assert [r[0] for r in doc.sheets["Pods"][1:] if r and r[0]] == ["web-1", "web-2", "web-3", "web-4"]
    doc.type("Deployments", 1, col, 1.0)
    apiserver.heartbeat("a", "10.0.0.1", 4000, 8192, [])
    assert [r[0] for r in doc.sheets["Pods"][1:] if r and r[0]] == ["web-1"]   # removed rows are cleared


def test_unavailable_libreoffice_is_a_503(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBOOK", "uno:" + str(tmp_path / "cluster.ods")); monkeypatch.setenv("TOKEN", "t")
    import apiserver, storage; importlib.reload(apiserver)
    class Down:
        lock = threading.RLock()
        def document(self): raise storage.Unavailable("LibreOffice does not answer")
    monkeypatch.setattr(unostore, "_live", lambda workbook: Down())
    import json, urllib.request, urllib.error
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), apiserver.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/?token=t&kind=pods", timeout=10)
        assert e.value.code == 503 and "unavailable" in json.loads(e.value.read())["error"]
        with pytest.raises(urllib.error.HTTPError) as e:             # the readiness probe sees it too
            urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/healthz", timeout=10)
        assert e.value.code == 503
    finally:
        srv.shutdown()


def test_logs_shipped_with_the_heartbeat_are_kept_for_kubectl_logs(api):
    apiserver, doc = api
    apiserver.upsert_deployment({"name": "web", "image": "nginx", "replicas": 1})
    apiserver.heartbeat("a", "10.0.0.1", 4000, 8192, [])
    apiserver.heartbeat("a", "10.0.0.1", 4000, 8192, [{"name": "web-1", "phase": "Running", "logs": "hello\n"}])
    assert [(r["name"], r["tail"]) for r in apiserver.read_tab("logs")] == [("web-1", "hello\n")]
    apiserver.scale("web", 0)
    apiserver.heartbeat("a", "10.0.0.1", 4000, 8192, [])
    assert apiserver.read_tab("logs") == []                      # a pod that is gone loses its log row


def test_healthz_answers_without_a_token(api, monkeypatch):
    apiserver, _ = api
    import json, urllib.request
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), apiserver.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/healthz", timeout=10) as r:
            assert r.status == 200 and json.loads(r.read()) == {"ok": True}
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/?token=wrong&kind=pods", timeout=10) as r:
            assert False, "a wrong token must not read the cluster"
    except urllib.error.HTTPError as e:
        assert e.code == 401
    finally:
        srv.shutdown()
