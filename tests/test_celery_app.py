import ssl

from celery import Celery

from packages.common.celery_app import _celery_redis_url


def test_tls_redis_url_is_accepted_and_verified():
    url = _celery_redis_url("rediss://default:pw@example.upstash.io:6379")
    app = Celery("t", broker=url, backend=url)
    assert app.backend.connparams["ssl_cert_reqs"] == ssl.CERT_REQUIRED


def test_other_urls_are_unchanged():
    for url in ("redis://localhost:6379/0", "rediss://h:1/0?ssl_cert_reqs=CERT_NONE"):
        assert _celery_redis_url(url) == url
