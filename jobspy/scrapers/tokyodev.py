from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date
from typing import Optional, List, Tuple
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from jobspy.model import (
    Scraper,
    ScraperInput,
    Site,
    JobPost,
    JobResponse,
    Location,
    Country,
    DescriptionFormat,
    JobType,
    Compensation,
    CompensationInterval,
)
from jobspy.scrapers.utils import (
    managed_playwright_context,
    setup_page,
    parse_proxy_string,
    remaining_timeout_ms,
)

from enum import Enum
from jobspy.scrapers.tokyodev_enums import JapaneseLevel, EnglishLevel, ApplicantLocation, Seniority, Salary

logger = logging.getLogger(__name__)


@dataclass
class JobSeed:
    job_url: str
    company_name: str | None
    skills: list[str]
    is_remote_hint: bool
    salary_text_hint: str | None
    tag_texts: list[str]


class TokyoDev(Scraper):
    def __init__(
        self,
        proxies: list[str] | str | None = None,
        ca_cert: str | None = None,
        user_agent: str | None = None,
    ):
        site = Site(Site.TOKYODEV)
        super().__init__(site, proxies=proxies, ca_cert=ca_cert, user_agent=user_agent)
        self.base_url = "https://www.tokyodev.com"

    def _parse_salary_to_comp(self, salary_text: str | None) -> Compensation | None:
        """
        Accepts list-page style: "¥7.5M ~ ¥14M"
        or detail-page style: "¥14M ~ ¥21M annually"
        """
        if not salary_text:
            return None

        text = salary_text.replace(",", "").strip()

        # TokyoDev examples show JPY with ¥ in the header/list tags.
        currency = "JPY" if "¥" in text or "JPY" in text.upper() else None

        # Handle both "14M" and "14.5M" forms (and tolerate trailing words like "annually").
        nums = re.findall(r"(\d+(?:\.\d+)?)\s*M", text.upper())
        if not nums:
            return None

        amounts = [float(x) * 1_000_000 for x in nums]
        min_amount = amounts[0]
        max_amount = amounts[1] if len(amounts) > 1 else None

        return Compensation(
            interval=CompensationInterval.YEARLY,
            min_amount=min_amount,
            max_amount=max_amount,
            currency=currency or "JPY",
        )

    def _build_jobs_url(
        self,
        scraper_input: ScraperInput,
        min_salary: Optional[Salary | str],
        japanese_requirements: Optional[List[JapaneseLevel | str]],
        english_requirements: Optional[List[EnglishLevel | str]],
        applicant_locations: Optional[List[ApplicantLocation | str]],
        seniorities: Optional[List[Seniority | str]],
        categories: Optional[List[str]],
    ) -> str:
        query_params: list[tuple[str, str]] = []

        # 1. Query
        query_params.append(("query[]", scraper_input.search_term or ""))

        # 2. Japanese Requirements
        if japanese_requirements:
            for req in japanese_requirements:
                val = req.value if isinstance(req, Enum) else req
                query_params.append(("japanese_requirement[]", val))

        # 3. English Requirements
        if english_requirements:
            for req in english_requirements:
                val = req.value if isinstance(req, Enum) else req
                query_params.append(("english_requirement[]", val))

        # 4. Remote Policy (Derived from scraper_input.is_remote)
        if scraper_input.is_remote:
            query_params.append(("remote_policy[]", "fully_remote"))
            query_params.append(("remote_policy[]", "partially_remote"))

        # 5. Applicant Locations
        if applicant_locations:
            for loc in applicant_locations:
                val = loc.value if isinstance(loc, Enum) else loc
                query_params.append(("applicant_location[]", val))

        # 6. Seniority
        if seniorities:
            for s in seniorities:
                val = s.value if isinstance(s, Enum) else s
                query_params.append(("seniority[]", val))

        # 7. Categories
        if categories:
            for c in categories:
                query_params.append(("category[]", c))

        # 8. Salary (Always append, even if empty, to match target format)
        salary_val = ""
        if min_salary:
            salary_val = min_salary.value if isinstance(min_salary, Enum) else str(min_salary)
        query_params.append(("salary", salary_val))

        return f"{self.base_url}/jobs?{urlencode(query_params)}"


    def _extract_seeds_from_list_page(self, page, results_wanted: int) -> list[JobSeed]:
        """Read one snapshot, keeping each job's metadata within its own row."""
        markup = page.locator("ul.list-inside").inner_html()
        soup = BeautifulSoup(markup, "html.parser")
        seeds: dict[str, JobSeed] = {}
        for card in soup.find_all("li", recursive=False):
            company = card.select_one("h2 a, h3 a")
            company_name = company.get_text(" ", strip=True) if company else None
            # The listing no longer uses a collapsible row controller. Job URLs
            # remain distinct from the /jobs/<filter> links on the same card.
            for link in card.find_all("a", href=True):
                href = link["href"].split("?", 1)[0].split("#", 1)[0].rstrip("/")
                path = href.removeprefix(self.base_url)
                if not re.fullmatch(r"/companies/[\w%-]+/jobs/[\w%.-]+", path):
                    # Older cards also used short URLs inside their title block.
                    if not (
                        re.fullmatch(r"/jobs/[\w%-]+", path)
                        and link.find_parent(attrs={"data-collapsable-list-target": "item"})
                        and (link.parent.name == "h4" or "font-bold" in link.parent.get("class", []))
                    ):
                        continue
                job_url = self.base_url + path
                if job_url in seeds or not link.get_text(strip=True):
                    continue

                tags: list[str] = []
                skills: list[str] = []
                salary = None
                remote = False
                tag_row = link.parent.find_next_sibling()
                if tag_row and "gap-2" in tag_row.get("class", []):
                    for tag in tag_row.select("a[href]"):
                        text = " ".join(tag.stripped_strings).removesuffix(" jobs")
                        if not text:
                            continue
                        tags.append(text)
                        lower = text.lower()
                        if "/jobs/salary-data" in tag["href"]:
                            salary = text
                        elif "remote" in lower:
                            remote = True
                        elif not any(word in lower for word in ("japanese", "resident", "apply from abroad")):
                            skills.append(text)
                seeds[job_url] = JobSeed(
                    job_url=job_url,
                    company_name=company_name,
                    skills=skills,
                    is_remote_hint=remote,
                    salary_text_hint=salary,
                    tag_texts=tags,
                )
                if len(seeds) >= results_wanted:
                    return list(seeds.values())
        return list(seeds.values())

    def _extract_header_requirements(self, detail_page) -> dict:
        """
        Extracts structured-ish header info without emojis:
        - company (safe selector within #job-header)
        - salary line containing ¥
        - japanese/english requirement strings (text contains 'Japanese'/'English')
        - remote boolean (header contains 'remote')
        - date_posted (from button with tooltip)
        """
        header = detail_page.locator("#job-header")
        out: dict = {
            "company_name": None,
            "salary_text": None,
            "japanese_req_text": None,
            "english_req_text": None,
            "is_remote": None,
            "date_posted": None,  # Add this field
        }
        
        # Company: link to /companies/... contains Company.
        try:
            company = header.locator("a[href^='/companies/'] span.font-bold")
            if company.count():
                out["company_name"] = company.first.inner_text().strip()
        except Exception:
            pass
        
        # Salary: find a span containing "¥" within the header.
        try:
            salary_candidates = header.locator("xpath=.//span[contains(., '¥')]").all_inner_texts()
            # Prefer the one that looks like a range.
            for s in salary_candidates:
                s2 = " ".join(s.split())
                if "¥" in s2 and ("~" in s2 or "M" in s2.upper()):
                    out["salary_text"] = s2
                    break
        except Exception:
            pass
        
        # Language requirements: tooltip spans show "Business Japanese" etc.
        try:
            tooltip_texts = header.locator("[data-controller='tooltip']").all_inner_texts()
            for t in tooltip_texts:
                t2 = " ".join(t.split())
                if "Japanese" in t2 and not out["japanese_req_text"]:
                    out["japanese_req_text"] = t2
                if "English" in t2 and not out["english_req_text"]:
                    out["english_req_text"] = t2
        except Exception:
            pass
        
        # Remote: keyword check in header text (e.g., "Fully remote ...").
        try:
            out["is_remote"] = "remote" in header.inner_text().lower()
        except Exception:
            pass
        
        # Date Posted: Extract from button with tooltip containing "Verified as active"
        try:
            # Find button with data-controller="tooltip" that contains date text
            date_button = header.locator("button[data-controller='tooltip']").first
            if date_button.count() > 0:
                # Get the tooltip attribute which contains the verification info
                tooltip_content = date_button.get_attribute("data-tooltip-content-value")
                
                # Extract date from tooltip "Verified as active January  8 2026"
                if tooltip_content and "Verified as active" in tooltip_content:
                    # Extract the date after "Verified as active"
                    match = re.search(r"Verified as active\s+(.+?)\.?$", tooltip_content)
                    if match:
                        date_str = match.group(1).strip()
                    else:
                        # Fallback: use button text
                        date_str = date_button.inner_text().strip()
                    
                    # Parse date string "January  8 2026" (note: double space handling)
                    # Normalize multiple spaces to single space
                    date_str = " ".join(date_str.split())
                    
                    # Parse the date
                    from datetime import datetime
                    parsed_date = datetime.strptime(date_str, "%B %d %Y").date()
                    out["date_posted"] = parsed_date
        except Exception as e:
            # If extraction fails, fallback to None (will use date.today() later)
            pass
        
        return out


    def scrape(
        self,
        scraper_input: ScraperInput,
        min_salary: Optional[str] = None,
        japanese_requirements: Optional[List[str]] = ["none", "basic"],
        english_requirements: Optional[List[str]] = None,
        applicant_locations: Optional[List[str]] = ["apply_from_abroad"],
        seniorities: Optional[List[str]] = ["intern", "junior", "intermediate"],
        categories: Optional[List[str]] = None,
    ) -> JobResponse:
        job_list: List[JobPost] = []

        proxy_str = None
        if self.proxies:
            if isinstance(self.proxies, list) and len(self.proxies) > 0:
                proxy_str = self.proxies[0]
            elif isinstance(self.proxies, str):
                proxy_str = self.proxies
        proxy = parse_proxy_string(proxy_str) if proxy_str else None
        if scraper_input.results_wanted <= 0:
            return JobResponse(jobs=[])
        # Leave time for browser cleanup and result delivery before the API hard timeout.
        timeout = max(scraper_input.request_timeout, 1)
        deadline = time.monotonic() + timeout - min(5, timeout / 4)

        with managed_playwright_context(
                proxy=proxy,
                user_agent=self.user_agent,
                request_timeout=scraper_input.request_timeout,
        ) as context:

            # Safer vs Cloudflare: do NOT block fonts/stylesheets; your utils only blocks images/media anyway.
            list_page = setup_page(context, block_resources=False)
            list_timeout_ms = remaining_timeout_ms(deadline)
            if list_timeout_ms <= 0:
                raise TimeoutError("TokyoDev listing timed out starting browser")
            list_page.set_default_timeout(list_timeout_ms)
            list_page.set_default_navigation_timeout(list_timeout_ms)

            url = self._build_jobs_url(
                scraper_input,
                min_salary,
                japanese_requirements,
                english_requirements,
                applicant_locations,
                seniorities,
                categories,
            )

            logger.info(f"Scraping TokyoDev at {url}")

            try:
                response = list_page.goto(url, timeout=list_timeout_ms, wait_until="domcontentloaded")
                if response is None or response.status >= 400:
                    status = response.status if response else "no response"
                    raise RuntimeError(f"TokyoDev listing returned HTTP {status}")
                # An empty search still renders the list, but it has zero height.
                list_page.wait_for_selector(
                    "ul.list-inside", state="attached",
                    timeout=max(1, min(5000, remaining_timeout_ms(deadline))),
                )
                seeds = self._extract_seeds_from_list_page(list_page, scraper_input.results_wanted)
            except (TimeoutError, PlaywrightTimeoutError) as exc:
                raise RuntimeError("TokyoDev listing timed out") from exc
            except RuntimeError:
                raise
            except Exception as exc:
                raise RuntimeError("TokyoDev listing could not be loaded or parsed") from exc

            if not seeds:
                if list_page.get_by_text("We cannot find any matching job for your selected filters").count():
                    return JobResponse(jobs=[])
                raise RuntimeError("TokyoDev listing has no recognized job links or empty-results notice")

            failure = "TokyoDev returned listings but no valid job details"
            for seed in seeds:
                if len(job_list) >= scraper_input.results_wanted:
                    break

                detail_timeout_ms = remaining_timeout_ms(deadline)
                if detail_timeout_ms <= 0:
                    failure = "TokyoDev detail request timed out"
                    logger.info("TokyoDev scrape reached its request timeout with %s jobs", len(job_list))
                    break

                detail_page = setup_page(context, block_resources=False)
                try:
                    detail_page.set_default_timeout(detail_timeout_ms)
                    detail_page.set_default_navigation_timeout(detail_timeout_ms)
                    response = detail_page.goto(
                        seed.job_url,
                        timeout=detail_timeout_ms,
                        wait_until="domcontentloaded",
                    )
                    if response is None or response.status >= 400:
                        status = response.status if response else "no response"
                        if status in (401, 403, 429):
                            # Stop requesting further pages on denial. JobScout uses
                            # HTTP 429 in the failure message to classify rate limits.
                            failure = f"TokyoDev detail returned HTTP {status}"
                            logger.warning("%s. Stopping after %d jobs", failure, len(job_list))
                            break
                        raise RuntimeError(f"TokyoDev detail returned HTTP {status}")
                    detail_timeout_ms = remaining_timeout_ms(deadline)
                    if detail_timeout_ms <= 0:
                        failure = "TokyoDev detail request timed out"
                        break
                    detail_page.set_default_timeout(detail_timeout_ms)

                    # Never ingest a challenge, error page or expired posting as a job.
                    heading = detail_page.locator("#job-header h1")
                    prose = detail_page.locator(".prose")
                    if not heading.count() or not prose.count():
                        raise ValueError("TokyoDev detail missing job heading or description")
                    title = heading.first.inner_text().strip()
                    description = prose.first.inner_text().strip()
                    if not title or not description:
                        raise ValueError("TokyoDev detail has an empty title or description")
                    if scraper_input.description_format == DescriptionFormat.HTML:
                        description = prose.first.inner_html()

                    header_info = self._extract_header_requirements(detail_page)
                    company_name = header_info.get("company_name") or seed.company_name

                    # Merge language requirements into description (JobPost has no dedicated fields).
                    lang_bits = []
                    if header_info.get("japanese_req_text"):
                        lang_bits.append(header_info["japanese_req_text"])
                    if header_info.get("english_req_text"):
                        lang_bits.append(header_info["english_req_text"])
                    if lang_bits:
                        description = "Language requirements: " + " | ".join(lang_bits) + "\n\n" + (description or "")

                    # Salary: prefer detail header salary; fallback to list salary tag.
                    salary_text = header_info.get("salary_text") or seed.salary_text_hint
                    compensation = self._parse_salary_to_comp(salary_text)

                    # Remote: prefer detail header evaluation; fallback to list tags.
                    is_remote = header_info.get("is_remote")
                    if is_remote is None:
                        is_remote = seed.is_remote_hint

                    # Apply link: some jobs are modal-based; keep best-effort external link if present.
                    job_url_direct = None
                    try:
                        apply_a = detail_page.locator("a:has-text('Apply')").first
                        if apply_a.count() > 0:
                            job_url_direct = apply_a.get_attribute("href")
                    except Exception:
                        pass

                    # Extract job ID from URL for uniqueness
                    job_id = seed.job_url.rstrip("/").rsplit("/", 1)[-1] if seed.job_url else "unknown"

                    job_post = JobPost(
                        id=f"td-{job_id}",
                        title=title,
                        company_name=company_name,
                        job_url=seed.job_url,
                        job_url_direct=job_url_direct,
                        location=Location(country=Country.JAPAN, city="Tokyo"),
                        description=description,
                        is_remote=is_remote,
                        date_posted=header_info.get("date_posted") or date.today(),
                        job_type=[],
                        compensation=compensation,
                        skills=seed.skills,
                    )
                    job_list.append(job_post)

                except (TimeoutError, PlaywrightTimeoutError):
                    failure = "TokyoDev detail request timed out"
                    logger.warning("%s. Stopping after %d jobs", failure, len(job_list))
                    break
                except Exception as e:
                    logger.error(f"Failed to process job {seed.job_url}: {e}")
                finally:
                    detail_page.close()
                    time.sleep(0.3)

            if not job_list:
                raise RuntimeError(failure)
            return JobResponse(jobs=job_list)
