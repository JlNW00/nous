import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from workers.fetch.adapters import infrastructure as infra


@pytest.mark.parametrize(
    ("domain", "skipped"),
    [("x.com", True), ("www.x.com", True), ("netflix.com", False), ("phoenix.com", False)],
)
def test_skip_list_matches_whole_domains(domain, skipped):
    assert infra._is_skipped(domain) is skipped


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "10.0.0.5", "[::1]"])
def test_non_public_hosts_are_not_probed(host):
    probe = infra.InfrastructureAdapter().probe_url(f"http://{host}/")
    assert probe["http_status"] is None
    assert "non-public" in probe["error"]


def test_redirect_hops_are_checked(monkeypatch):
    seen = []
    original = infra._require_public_host

    def allow_first_hop(request):
        seen.append(str(request.url))
        if len(seen) > 1:
            original(request)

    monkeypatch.setattr(infra, "_require_public_host", allow_first_hop)

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = infra.InfrastructureAdapter().client
        with pytest.raises(httpx.UnsupportedProtocol):
            client.get(f"http://127.0.0.1:{server.server_port}/")
    finally:
        server.shutdown()
    assert len(seen) == 2
