"""Verify the English employee journey in local Chromium."""

import argparse
import json
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from scripts.policy_portal_check import sign_in


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--chromium")
    args = p.parse_args()
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=args.chromium)
        with browser.new_context(locale="en-US") as ctx:
            page = sign_in(ctx, "employee", base_url="http://127.0.0.1:18865")
            page.set_default_timeout(90000)
            expect(page.get_by_role("heading", name="Employee handbook")).to_be_visible()

            def submit(text):
                page.locator("#question").fill(text)
                page.get_by_role("button", name="Ask", exact=True).click()

            submit(
                "I lost my receipt for a work trip. What should I attach, and when should I expect reimbursement?"
            )
            expect(page.locator("#answer")).to_contain_text("PDF", timeout=90000)
            expect(page.locator("label[for=question]")).to_have_text("Add the missing detail")
            submit("I am an employee of GitLab Inc.")
            expect(page.locator("#answer")).to_contain_text("7 business days", timeout=90000)
            page.reload()
            expect(page.locator("#answer")).to_contain_text("7 business days", timeout=90000)
            with page.expect_popup() as popup:
                page.locator("#sources a").first.click()
            expect(popup.value.locator("main")).to_contain_text("Missing Receipt Affidavit")
            page.get_by_role("button", name="Start a new question").click()
            expect(page.locator("#result")).to_be_hidden()
            report = {
                "chromium": browser.version,
                "checks": [
                    "OIDC sign-in",
                    "English homepage",
                    "partial answer and clarification",
                    "follow-up",
                    "receipt after refresh",
                    "canonical source link",
                    "new question",
                ],
            }
        browser.close()
    Path("eval/results/handbook_en/browser.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
