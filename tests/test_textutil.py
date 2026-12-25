from jobautomation import textutil as T


def test_funding_regex_hits():
    assert T.is_funding_news("Acme raises $12M Series A led by Sequoia")
    assert T.is_funding_news("startup bags seed funding from YC")
    assert T.is_funding_news("Company secures 40 crore in funding round")
    assert not T.is_funding_news("Company launches new pricing page")


def test_unpaid_beats_paid():
    assert T.is_unpaid("This is an unpaid internship opportunity")
    assert T.is_unpaid("volunteer intern, no stipend")
    assert not T.is_unpaid("paid internship with monthly stipend")
    assert T.looks_paid("stipend of ₹15,000 per month")
    assert T.looks_paid("$2,000/month stipend")


def test_unpaid_word_boundary():
    # 'unpaid' must not trigger PAID_RE via \bpaid\b
    assert not T.looks_paid("unpaid internship")
    assert T.is_unpaid("unpaid internship")


def test_remote_detection():
    assert T.looks_remote("This role is fully remote worldwide")
    assert T.looks_remote("work from anywhere, UTC+5:30 friendly")
    assert not T.looks_remote("onsite in Bengaluru office only")


def test_extract_emails_filters():
    text = "mail me at founder@acme.ai or noreply@github.com or image@example.com; cc Founder.Last+tag@acme-ventures.io"
    emails = T.extract_emails(text)
    assert "founder@acme.ai" in emails
    assert "noreply@github.com" not in emails
    assert "image@example.com" not in emails


def test_normalize_domain():
    assert T.normalize_domain("https://www.Acme.ai/about?x=1") == "acme.ai"
    assert T.normalize_domain("acme.ai") == "acme.ai"
    assert T.normalize_domain("sub.team.acme.ai:443/path") == "sub.team.acme.ai"


def test_extract_outbound_domain_skips_news_and_assets():
    html = '''<a href="https://techcrunch.com/2026/01/01/x">source</a>
              <a href="https://twitter.com/founder">tweet</a>
              <img src="https://logosite.com/logo.png">
              <a href="https://www.acme-startup.ai/launch">their site</a>'''
    assert T.extract_outbound_domain(html) == "acme-startup.ai"


def test_guess_patterns():
    pats = T.guess_patterns("Ada", "Sharma", "https://www.acme.ai/")
    assert pats[0] == "ada@acme.ai"
    assert "ada.sharma@acme.ai" in pats
    assert "asharma@acme.ai" in pats


def test_strip_html():
    assert "hello world" in T.strip_html("<p>hello <b>world</b></p><script>var x=1</script>")


def test_is_freemail():
    assert T.is_freemail("gmail.com")
    assert T.is_freemail("https://outlook.com/")
    assert not T.is_freemail("acme.ai")
