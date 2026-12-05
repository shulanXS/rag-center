"""Exercise sign-in, a cited answer, and the authorized source view in Chromium."""

import argparse
import json
import os
import re
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--chromium")
    p.add_argument("--out", required=True, type=Path)
    a = p.parse_args()
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=a.chromium)
        with browser.new_context(locale="en-US") as ctx:
            page = ctx.new_page()
            page.goto(os.getenv("KNOWLEDGE_PUBLIC_URL", "http://127.0.0.1:18965"))
            page.get_by_role("link", name="Sign in").click()
            page.locator('input[name="username"]').fill("employee")
            page.locator('input[name="password"]').fill("demo-employee-only")
            page.locator('input[type="submit"],button[type="submit"]').first.click()
            expect(page.get_by_role("heading", name="Ask the knowledge base")).to_be_visible()
            page.get_by_label("Your question").fill(
                "Which Zendesk tag marks a customer complaint for review?"
            )
            page.get_by_role("button", name="Find an answer").click()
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
