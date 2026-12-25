import dns.resolver

from jobautomation import verify


def test_syntax():
    assert verify.syntax_ok("a@b.co")
    assert not verify.syntax_ok("a@b")
    assert not verify.syntax_ok("nope")


def test_disposable():
    assert verify.disposable("x@mailinator.com")
    assert not verify.disposable("x@acme.ai")


def test_role_account():
    assert verify.is_role_account("careers@acme.ai")
    assert not verify.is_role_account("founder@acme.ai")


def test_mx_ok_path(monkeypatch):
    monkeypatch.setattr(verify, "mx_records", lambda d, timeout=6.0: ["mx1.google.com"])
    assert verify.has_mx("person@acme.ai") is True


def test_no_mx_and_no_a(monkeypatch):
    monkeypatch.setattr(verify, "mx_records", lambda d, timeout=6.0: [])

    class FakeResolver:
        def __init__(self, configure=True): pass
        def resolve(self, domain, rdtype):
            raise dns.resolver.NXDOMAIN()

    monkeypatch.setattr(verify.dns.resolver, "Resolver", FakeResolver)
    assert verify.has_mx("person@acme.ai") is False


def test_verify_email_mx_only(monkeypatch, settings):
    monkeypatch.setattr(verify, "mx_records", lambda d, timeout=6.0: ["mx.acme.ai"])
    status, detail = verify.verify_email("founder@acme.ai", settings)
    assert status == "mx_ok"


def test_verify_email_hunter_valid(monkeypatch, settings):
    monkeypatch.setattr(verify, "mx_records", lambda d, timeout=6.0: ["mx.acme.ai"])
    status, detail = verify.verify_email("founder@acme.ai", settings,
                                         hunter_verifier=lambda e: "valid")
    assert status == "valid"
    assert "hunter" in detail


def test_verify_email_disposable(settings):
    status, _ = verify.verify_email("x@mailinator.com", settings)
    assert status == "invalid"


def test_send_gate_requires_verified(settings):
    assert "mx_ok" not in settings.sendable_verify_statuses
    assert {"valid", "accept_all"} <= settings.sendable_verify_statuses
