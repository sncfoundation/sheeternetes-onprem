"""kubelet.sh with an unreliable apiserver: it may only remove containers on a valid
answer that lists the pods of the node. Needs bash, curl and jq, not Docker
(tests/fake-docker.sh stands in for it).
"""
import http.server, json, os, shutil, subprocess, threading, time
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
KUBELET = os.environ.get("KUBELET", os.path.join(os.path.dirname(HERE), "kubelet.sh"))
pytestmark = pytest.mark.skipif(not all(map(shutil.which, ("bash", "curl", "jq"))),
                                reason="needs bash, curl, jq")

def pods(*names):
    return 200, json.dumps({"pods": [{"name": n, "deployment": "web", "image": "nginx", "command": "",
                                      "cpu_req": 100, "mem_req": 64, "desired": "Running"} for n in names]})

def wait_for(pred, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        if pred(): return True
        time.sleep(0.05)
    return False


class Node:
    """One kubelet.sh against a fake apiserver that always gives self.answer."""
    def __init__(self, tmp):
        self.answer, self.beats, self.log = pods("web-1", "web-2"), 0, tmp / "kubelet.log"
        self.containers = tmp / "containers"; self.containers.mkdir()
        (tmp / "bin").mkdir(); (tmp / "bin" / "docker").symlink_to(os.path.join(HERE, "fake-docker.sh"))
        shutil.copy(KUBELET, tmp / "kubelet.sh")   # a copy, so that a local .skctl.env is not read
        node = self

        class Apiserver(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                node.beats += 1
                if node.answer is None: return      # hang up without a reply
                status, body = node.answer
                self.send_response(status); self.end_headers(); self.wfile.write(body.encode())
            def log_message(self, *a): pass

        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Apiserver)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        env = dict(os.environ, PATH=f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}", FAKE_DOCKER_DIR=str(self.containers),
                   WEBAPP_URL=f"http://127.0.0.1:{self.http.server_port}/", TOKEN="t", NODE_NAME="node-a",
                   NODE_IP="127.0.0.1", INTERVAL="0.1", SK_SECRET_DIR=str(tmp / "secrets"))
        self.proc = subprocess.Popen(["bash", str(tmp / "kubelet.sh")], env=env,
                                     stdout=self.log.open("w"), stderr=subprocess.STDOUT)

    def running(self): return sorted(os.listdir(self.containers))

    def ticks(self):
        """Wait until the kubelet has handled the current answer, or has died."""
        start = self.beats
        assert wait_for(lambda: self.beats >= start + 3 or self.proc.poll() is not None)

    def stop(self):
        self.proc.kill(); self.proc.wait(); self.http.shutdown(); self.http.server_close()


@pytest.fixture
def node(tmp_path):
    n = Node(tmp_path)
    try:
        assert wait_for(lambda: n.running() == ["sk_web-1", "sk_web-2"]), n.log.read_text()
        yield n
    finally:
        n.stop()


@pytest.mark.parametrize("answer", [
    pytest.param(None, id="connection dropped"),
    pytest.param((500, '{"pods":[]}'), id="HTTP 500 with JSON"),
    pytest.param((401, '{"error":"unauthorized"}'), id="HTTP 401"),
    pytest.param((200, ""), id="empty body"),
    pytest.param((200, "<!DOCTYPE html>\n<html><title>Sign in</title></html>"), id="HTML with status 200"),
    pytest.param((200, '{"error":"unauthorized"}'), id="error with status 200"),
    pytest.param((200, '{"error":"internal","pods":[]}'), id="error together with a pod list"),
    pytest.param((200, "{}"), id="JSON without pods"),
    pytest.param((200, '{"pods":null}'), id="pods null"),
    pytest.param((200, '{"pods":[{"name":"web-1"'), id="truncated JSON"),
    pytest.param((200, '{"pods":[{}]}'), id="a pod without a name"),
])
def test_no_valid_answer_changes_nothing(node, answer):
    node.answer = answer
    node.ticks()
    assert node.proc.poll() is None, node.log.read_text()
    assert node.running() == ["sk_web-1", "sk_web-2"]
    assert "keeping running pods" in node.log.read_text()
    # the apiserver is back: converge again
    node.answer = pods("web-2", "web-3")
    assert wait_for(lambda: node.running() == ["sk_web-2", "sk_web-3"]), node.log.read_text()


def test_a_valid_empty_list_removes_every_pod(node):
    node.answer = pods()
    assert wait_for(lambda: node.running() == []), node.log.read_text()
