"""
Extracting jobs from page HTML, including aggregator company attribution.
Run with: python -m pytest backend/test -v
"""

from html_extraction import extract_jobs_from_html


# ===========================================================================
# HTML extraction
# ===========================================================================

def test_extract_from_link_tags():
    html = '<html><body><a href="/jobs/123">Software Engineering Intern</a><a href="/about">About Us</a></body></html>'
    jobs = extract_jobs_from_html(html, "TestCompany", "https://example.com")
    titles = [j["title"] for j in jobs]
    assert any("Software Engineering Intern" in t for t in titles)

def test_extract_keeps_same_title_with_different_hrefs():
    """Page-level dedup must not swallow two distinct reqs sharing a title."""
    html = ('<html><body>'
            '<a href="/jobs/123">Software Engineering Intern</a>'
            '<a href="/jobs/456">Software Engineering Intern</a>'
            '</body></html>')
    jobs = extract_jobs_from_html(html, "TestCompany", "https://example.com")
    links = {j["link"] for j in jobs if j["title"] == "Software Engineering Intern"}
    assert links == {"https://example.com/jobs/123", "https://example.com/jobs/456"}

def test_extract_collapses_identical_title_and_href():
    """The same anchor matched by several selectors is still one job."""
    html = '<html><body><h3><a href="/jobs/123">Software Engineering Intern</a></h3></body></html>'
    jobs = extract_jobs_from_html(html, "TestCompany", "https://example.com")
    assert len([j for j in jobs if j["title"] == "Software Engineering Intern"]) == 1

def test_empty_html_returns_empty():
    jobs = extract_jobs_from_html("", "TestCompany", "https://example.com")
    assert jobs == []

def test_no_jobs_in_html():
    html = "<html><body><p>Welcome to our site</p></body></html>"
    jobs = extract_jobs_from_html(html, "TestCompany", "https://example.com")
    assert jobs == []


# ===========================================================================
# Aggregator company attribution — fixtures mirror real markup verified live
# ===========================================================================

def test_extract_finds_company_on_linkedin_shaped_page():
    html = '''
    <div class="base-search-card__info">
      <h3 class="base-search-card__title"><a href="/jobs/view/123">Automation Student</a></h3>
      <h4 class="base-search-card__subtitle"><a href="/company/radware">Radware</a></h4>
    </div>'''
    jobs = extract_jobs_from_html(html, "LinkedIn", "https://www.linkedin.com", is_aggregator=True)
    assert any(j["site"] == "Radware" for j in jobs)

def test_extract_finds_company_on_indeed_shaped_page():
    html = '''
    <div>
      <h2><a href="/rc/clk?jk=abc123">QA Student</a></h2>
      <span data-testid="company-name">Amdocs</span>
    </div>'''
    jobs = extract_jobs_from_html(html, "Indeed", "https://il.indeed.com", is_aggregator=True)
    assert any(j["site"] == "Amdocs" for j in jobs)

def test_extract_finds_company_on_glassdoor_shaped_page():
    html = '''
    <div>
      <a href="/job/view/456">Junior Backend Engineer</a>
      <span class="EmployerProfile_compactEmployerName__9MGcV">Applied Materials</span>
    </div>'''
    jobs = extract_jobs_from_html(html, "GlassDoor", "https://www.glassdoor.com", is_aggregator=True)
    assert any(j["site"] == "Applied Materials" for j in jobs)

def test_extract_falls_back_to_site_name_when_no_company_found():
    html = '<a href="/jobs/view/789">Backend Intern</a>'
    jobs = extract_jobs_from_html(html, "LinkedIn", "https://www.linkedin.com", is_aggregator=True)
    assert any(j["site"] == "LinkedIn" for j in jobs)

def test_extract_ignores_company_markup_when_not_an_aggregator():
    """A company's own career page shouldn't have its job's 'site' overridden by stray markup."""
    html = '''
    <div>
      <a href="/careers/123">Backend Intern</a>
      <span class="subtitle">Some unrelated widget text</span>
    </div>'''
    jobs = extract_jobs_from_html(html, "Wiz", "https://www.wiz.io")  # is_aggregator defaults False
    assert any(j["site"] == "Wiz" for j in jobs)
