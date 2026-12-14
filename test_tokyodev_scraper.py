import unittest
from unittest.mock import Mock, patch

from jobspy.model import JobResponse, ScraperInput, Site
from jobspy.scrapers.tokyodev import TokyoDev


class _ListingLocator:
    def __init__(self, markup: str) -> None:
        self.markup = markup

    def inner_html(self) -> str:
        return self.markup


class _ListingPage:
    def __init__(self, markup: str) -> None:
        self.markup = markup

    def locator(self, selector: str) -> _ListingLocator:
        assert selector == "ul.list-inside"
        return _ListingLocator(self.markup)


class TokyoDevScraperTestCase(unittest.TestCase):
    def test_seed_extraction_uses_one_listing_markup_snapshot(self) -> None:
        markup = """
        <li>
          <h3><a>Example Co</a></h3>
          <div data-collapsable-list-target="item">
            <div class="text-lg font-bold"><a href="/jobs/engineer">Engineer</a></div>
            <div class="flex gap-2">
              <a href="/jobs/salary-data">¥8M ~ ¥12M</a>
              <a href="/jobs?remote_policy=fully_remote">Fully Remote</a>
              <a href="/jobs?skill=python">Python</a>
            </div>
          </div>
        </li>
        """

        seeds = TokyoDev()._extract_seeds_from_list_page(_ListingPage(markup), 1)

        self.assertEqual(len(seeds), 1)
        self.assertEqual(seeds[0].job_url, "https://www.tokyodev.com/jobs/engineer")
        self.assertEqual(seeds[0].company_name, "Example Co")
        self.assertTrue(seeds[0].is_remote_hint)
        self.assertEqual(seeds[0].salary_text_hint, "¥8M ~ ¥12M")
        self.assertEqual(seeds[0].skills, ["Python"])


CURRENT_LIST = """
<li id="company_acme">
  <a href="/companies/acme"><img alt=""></a>
  <h2><a href="/companies/acme">ACME Japan</a></h2>
  <div class="relative mt-4 pl-4">
    <div class="relative first:mt-0 mt-4">
      <div class="text-lg font-bold mb-1">
        <a class="font-bold" href="/companies/acme/jobs/mobile">Mobile Engineer</a>
      </div>
      <div class="flex gap-2 flex-wrap">
        <a class="tag" href="/jobs/salary-data">¥8M ~ ¥10.5M</a>
        <a class="tag" href="/jobs/apply-from-abroad">Apply from abroad</a>
        <a class="tag" href="/jobs/partially-remote">Partially remote</a>
        <a class="tag" href="/jobs/swift">Swift <span class="sr-only">jobs</span></a>
      </div>
    </div>
    <a href="/companies/acme/jobs/mobile?featured=1">Mobile</a>
    <a href="https://elsewhere.invalid/companies/acme/jobs/bad">Not a job</a>
    <div>
      <div><a href="/companies/acme/jobs/backend">Backend Engineer</a></div>
      <div class="flex gap-2">
        <a class="tag" href="/jobs/python">Python</a>
      </div>
    </div>
  </div>
</li>
"""


class TokyoDevListingTests(unittest.TestCase):
    def test_current_company_links_keep_tags_separate_and_count_unique_jobs(self) -> None:
        seeds = TokyoDev()._extract_seeds_from_list_page(_ListingPage(CURRENT_LIST), 2)
        self.assertEqual([s.job_url for s in seeds], [
            "https://www.tokyodev.com/companies/acme/jobs/mobile",
            "https://www.tokyodev.com/companies/acme/jobs/backend",
        ])
        self.assertEqual(seeds[0].company_name, "ACME Japan")
        self.assertEqual(seeds[0].skills, ["Swift"])
        self.assertEqual(seeds[0].salary_text_hint, "¥8M ~ ¥10.5M")
        self.assertTrue(seeds[0].is_remote_hint)
        self.assertEqual(seeds[1].skills, ["Python"])
        self.assertIsNone(seeds[1].salary_text_hint)
        self.assertFalse(seeds[1].is_remote_hint)
        self.assertEqual(len(TokyoDev()._extract_seeds_from_list_page(_ListingPage(CURRENT_LIST), 1)), 1)

    def _run(self, listing: Mock, *details: Mock) -> JobResponse:
        request = ScraperInput(site_type=[Site.TOKYODEV], results_wanted=max(1, len(details)))
        with patch("jobspy.scrapers.tokyodev.managed_playwright_context"), \
             patch("jobspy.scrapers.tokyodev.setup_page", side_effect=[listing, *details]), \
             patch("jobspy.scrapers.tokyodev.time.sleep"):
            return TokyoDev().scrape(request)

    @staticmethod
    def _page(markup: str = CURRENT_LIST, status: int = 200) -> Mock:
        page = Mock()
        page.goto.return_value.status = status
        page.locator.return_value.inner_html.return_value = markup
        page.get_by_text.return_value.count.return_value = 0
        return page

    def test_only_explicit_empty_filter_results_succeed_without_jobs(self) -> None:
        listing = self._page("")
        listing.get_by_text.return_value.count.return_value = 1
        self.assertEqual(self._run(listing).jobs, [])
        self.assertEqual(listing.wait_for_selector.call_args.kwargs["state"], "attached")
        for markup in ("", "<li>Unexpected markup</li>"):
            with self.assertRaisesRegex(RuntimeError, "listing"):
                self._run(self._page(markup))

    def test_http_failures_and_navigation_errors_fail_the_task(self) -> None:
        for status in (403, 429, 503):
            with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                self._run(self._page(status=status))
        listing = self._page()
        listing.goto.side_effect = TimeoutError("navigation failed")
        with self.assertRaisesRegex(RuntimeError, "listing timed out"):
            self._run(listing)

    def test_access_denials_stop_further_requests_and_preserve_status(self) -> None:
        for status in (401, 403, 429):
            refused = self._page(status=status)
            next_job = self._page()
            with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                self._run(self._page(), refused, next_job)
            refused.close.assert_called_once()
            next_job.goto.assert_not_called()

    def test_error_pages_are_never_job_descriptions(self) -> None:
        detail = self._page(status=404)
        missing = self._page()
        missing.locator.return_value.count.return_value = 0
        with self.assertRaisesRegex(RuntimeError, "detail"):
            self._run(self._page(), detail, missing)
        detail.close.assert_called_once()
        missing.close.assert_called_once()

    def test_keeps_valid_description_when_another_job_disappears(self) -> None:
        detail = self._page()
        detail.locator.return_value.count.return_value = 1
        detail.locator.return_value.first.inner_text.return_value = "Real job content"
        detail.locator.return_value.first.get_attribute.return_value = None
        with patch.object(TokyoDev, "_extract_header_requirements", return_value={}):
            jobs = self._run(self._page(), detail, self._page(status=404)).jobs
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].description, "Real job content")
        self.assertEqual(jobs[0].company_name, "ACME Japan")


if __name__ == "__main__":
    unittest.main()
