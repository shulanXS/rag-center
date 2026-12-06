"""Exercise sign-in, a cited answer, and the authorized source view in Chromium."""

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import expect, sync_playwright


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--chromium")
    p.add_argument(
        "--mixed",
        action="store_true",
        help="Follow a PDF and a Markdown citation from the same private answer.",
    )
    p.add_argument("--out", required=True, type=Path)
    a = p.parse_args()
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=a.chromium)
        with browser.new_context(locale="en-US") as ctx:
            page = ctx.new_page()
            page.goto(os.getenv("KNOWLEDGE_PUBLIC_URL", "http://127.0.0.1:18965"))
            page.get_by_role("link", name="Sign in").click()
            username = "hr" if a.mixed else "employee"
            page.locator('input[name="username"]').fill(username)
            page.locator('input[name="password"]').fill(f"demo-{username}-only")
            page.locator('input[type="submit"],button[type="submit"]').first.click()
            expect(page.get_by_role("heading", name="Ask the knowledge base")).to_be_visible()
            page.get_by_label("Your question").fill(
                "Under the FY2025 bulletin what is the standard CONUS M&IE rate, and does a complimentary hotel meal affect per diem?"
                if a.mixed
                else "Which Zendesk tag marks a customer complaint for review?"
            )
            page.get_by_role("button", name="Find an answer").click()
            if a.mixed:
                receipt = page.get_by_role("link", name="Reopen this private answer")
                expect(receipt).to_be_visible(timeout=120000)
                receipt.click()
                pdf = page.locator('article a[href*="?region="]').first
                md = page.locator('article a[href*="#L"]').first
                expect(pdf).to_be_visible()
                md_url = md.get_attribute("href")
                md_quote = md.locator("xpath=preceding-sibling::blockquote[1]").inner_text()
                pdf_quote = pdf.locator("xpath=preceding-sibling::blockquote[1]").inner_text()
                pdf.click()
                expect(page.locator("blockquote")).to_contain_text(pdf_quote)
                image = page.get_by_role("img")
                expect(image).to_be_visible()
                page.wait_for_function("document.querySelector('img').naturalWidth > 0")
                original = page.get_by_role("link", name="Open pinned PDF")
                response = ctx.request.get(
                    urljoin(page.url, original.get_attribute("href")).split("#")[0]
                )
                assert response.ok and response.body().startswith(b"%PDF")
                page.goto(urljoin(page.url, md_url))
                expect(page.locator(":target")).to_contain_text(md_quote)
                report = {
                    "browser": browser.version,
                    "identity": username,
                    "sign_in": True,
                    "private_receipt_reopened": True,
                    "pdf_region_rendered": True,
                    "original_pdf_opened": True,
                    "markdown_quote_opened": True,
                }
            else:
                link = page.locator("article a").first
                expect(link).to_be_visible(timeout=120000)
                quote = page.locator("article blockquote").first.inner_text()
                link.click()
                expect(page.locator(":target")).to_contain_text(quote, timeout=10000)
                original = page.get_by_role("link", name="Open the complete revision on GitLab")
                expect(original).to_have_attribute(
                    "href", re.compile(r"^https://gitlab\.com/.+/-/blob/[0-9a-f]{40}/.+#L\d+$")
                )
                report = {
                    "pinned_full_document_link": True,
                    "browser": browser.version,
                    "identity": "employee",
                    "sign_in": True,
                    "answer_visible": True,
                    "source_line_opened": True,
                    "source_fragment": page.url.split("#")[-1],
                }
        browser.close()
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
