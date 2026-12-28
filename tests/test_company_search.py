"""Offline tests for funding-news company website resolution (Gemini + Bing + homepage verification)."""
import jobautomation.company_search as cs


class _Resp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text + "<!-- filler -->" * 20  # realistic page length (>200 chars)


def _page(text):
    return _Resp(200, f"<html><body>{text}</body></html>")


def _bing_html(*results):
    parts = []
    for title, cite_url, snippet in results:
        parts.append(
            f'<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=a1test">{title}</a></h2>'
            f'<div class="b_caption"><p>{snippet}</p><cite>{cite_url}</cite></div></li>'
        )
    return "<html><body>" + "".join(parts) + "</body></html>"


def test_parse_bing_results_reads_cite_and_skips_junk():
    page = _bing_html(
        ("Five Lasercut | Metal", "https://fivelasercut.com", "Precision engineering"),
        ("UIDAI", "https://www.gov.in/aadhaar", "Aadhaar card"),
        ("Share", "https://api.whatsapp.com/send?text=hi", "WhatsApp"),
    )
    out = cs.parse_bing_results(page)
    assert [r["domain"] for r in out] == ["fivelasercut.com"]
    assert out[0]["title"] == "Five Lasercut | Metal"


def test_is_junk_blocks_share_social_and_data_sites():
    assert cs._is_junk("whatsapp.com")
    assert cs._is_junk("www.thekredible.com")
    assert cs._is_junk("api.whatsapp.com")
    assert cs._is_junk("linkedin.com")
    assert not cs._is_junk("fivelasercut.com")


def test_verify_site_requires_name_in_domain_and_page(monkeypatch):
    monkeypatch.setattr(cs.http, "get",
                        lambda url, **kw: _Resp(200, "<html><title>Acme</title><body>Acme builds tools</body></html>"))
    assert cs._verify_site("acme.io", ["acme"])
    assert not cs._verify_site("acme.io", ["zouk"])


def test_verify_site_rejects_parked_domain(monkeypatch):
    monkeypatch.setattr(cs.http, "get",
                        lambda url, **kw: _Resp(200, "<html><body>Zouk domain is for sale - buy this domain</body></html>"))
    assert not cs._verify_site("zouk.co.in", ["zouk"])


def test_resolve_uses_gemini_candidate_when_verified(monkeypatch):
    class _G:
        def generate_json(self, prompt, **kw):
            return {"domains": ["dead-example.com", "zouk.co.in"]}

    def fake_get(url, **kw):
        if url.startswith("https://www.bing.com/search"):
            return _Resp(200, "")
        if "zouk.co.in" in url:
            return _Resp(200, "<html><body>Zouk vegan bags official store</body></html>")
        return _Resp(404, "")

    monkeypatch.setattr(cs.http, "get", fake_get)
    assert cs.resolve_company_domain("Zouk", context="Vegan bags brand", gemini=_G()) == "zouk.co.in"


def test_resolve_bing_context_ranking_disambiguates_brand(monkeypatch):
    class _G:
        def generate_json(self, prompt, **kw):
            return {"domains": []}

    page = _bing_html(
        ("BOUNCE INC | Indoor Trampoline Park", "https://bounceinc.in", "Trampoline adventure park in India"),
        ("Bounce | Electric scooters, from factory floor to last mile", "https://bouncedaily.in", "Electric two-wheelers"),
    )

    def fake_get(url, **kw):
        if url.startswith("https://www.bing.com/search"):
            return _Resp(200, page)
        if "bouncedaily.in" in url:
            return _Resp(200, "<html><body>Bounce electric scooters, from factory floor to last mile</body></html>")
        return _Resp(403, "")

    monkeypatch.setattr(cs.http, "get", fake_get)
    assert cs.resolve_company_domain("Bounce", context="Electric two-wheeler startup raised $27M",
                                     gemini=_G()) == "bouncedaily.in"


def test_resolve_returns_empty_when_no_candidate_verifies(monkeypatch):
    class _G:
        def generate_json(self, prompt, **kw):
            return {"domains": ["unknown.io"]}

    monkeypatch.setattr(cs.http, "get", lambda url, **kw: _Resp(404, ""))
    assert cs.resolve_company_domain("Kintai", context="Physical AI", gemini=_G()) == ""


def test_direct_candidates_build_slugs_from_company_name():
    cands = cs._direct_candidates("Helios Tech Labs", ["helios", "tech", "labs"])
    assert "heliostechlabs.com" in cands and "heliostechlabs.in" in cands
    assert "heliostech.com" in cands and "helios.com" in cands


def test_verify_site_rejects_same_first_word_other_industry(monkeypatch):
    pages = {
        "heliosindia.com": "<html><body>Premium Shoe Care & Foot Care | Helios India. Best shoe care products.</body></html>",
        "heliostechlabs.com": "<html><body>Helios Tech Labs - Zoho Partner, custom software and web development.</body></html>",
    }

    def fake_get(url, **kw):
        for dom, html in pages.items():
            if dom in url:
                return _Resp(200, html)
        return _Resp(404, "")

    monkeypatch.setattr(cs.http, "get", fake_get)
    tokens = ["helios", "tech", "labs"]
    assert not cs._verify_site("heliosindia.com", tokens)
    assert cs._verify_site("heliostechlabs.com", tokens)


def test_resolve_prefers_direct_slug_over_wrong_llm_domain(monkeypatch):
    class _G:
        def generate_json(self, prompt, **kw):
            return {"domains": ["heliosindia.com"]}

    def fake_get(url, **kw):
        if url.startswith("https://www.bing.com/search"):
            return _Resp(200, "")
        if "heliostechlabs.com" in url:
            return _Resp(200, "<html><body>Helios Tech Labs - Zoho Partner and software company</body></html>")
        if "heliosindia.com" in url:
            return _Resp(200, "<html><body>Premium Shoe Care & Foot Care | Helios India</body></html>")
        return _Resp(404, "")

    monkeypatch.setattr(cs.http, "get", fake_get)
    assert cs.resolve_company_domain("Helios Tech Labs", context="Zoho partner in Mohali", gemini=_G()) == \
        "heliostechlabs.com"


def test_direct_candidates_build_slugs_from_company_name():
    cands = cs._direct_candidates("Helios Tech Labs", ["helios", "tech", "labs"])
    assert "heliostechlabs.com" in cands and "heliostechlabs.in" in cands
    assert "heliostech.com" in cands and "helios.com" in cands


def test_verify_site_rejects_same_first_word_other_industry(monkeypatch):
    pages = {
        "heliosindia.com": "<html><body>Premium Shoe Care & Foot Care | Helios India. Best shoe care products.</body></html>",
        "heliostechlabs.com": "<html><body>Helios Tech Labs - Zoho Partner, custom software and web development.</body></html>",
    }

    def fake_get(url, **kw):
        for dom, html in pages.items():
            if dom in url:
                return _Resp(200, html)
        return _Resp(404, "")

    monkeypatch.setattr(cs.http, "get", fake_get)
    tokens = ["helios", "tech", "labs"]
    assert not cs._verify_site("heliosindia.com", tokens)
    assert cs._verify_site("heliostechlabs.com", tokens)


def test_resolve_prefers_direct_slug_over_wrong_llm_domain(monkeypatch):
    class _G:
        def generate_json(self, prompt, **kw):
            return {"domains": ["heliosindia.com"]}

    def fake_get(url, **kw):
        if url.startswith("https://www.bing.com/search"):
            return _Resp(200, "")
        if "heliostechlabs.com" in url:
            return _Resp(200, "<html><body>Helios Tech Labs - Zoho Partner and software company</body></html>")
        if "heliosindia.com" in url:
            return _Resp(200, "<html><body>Premium Shoe Care & Foot Care | Helios India</body></html>")
        return _Resp(404, "")

    monkeypatch.setattr(cs.http, "get", fake_get)
    assert cs.resolve_company_domain("Helios Tech Labs", context="Zoho partner in Mohali", gemini=_G()) == \
        "heliostechlabs.com"
