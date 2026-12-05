"""Exercise the English employee journey in local Chromium."""

import argparse
import json
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from scripts.policy_portal_check import sign_in


def exercise(browser):
    with browser.new_context(locale="en-US") as employee:
        page = sign_in(employee, "employee")
        expect(page.locator("html")).to_have_attribute("lang", "en")

        def submit(message):
            page.locator("#question").fill(message)
            page.get_by_role("button", name="Ask", exact=True).click()

        submit("The conference block is cheaper than Navan. Can I book directly?")
        expect(page.locator("#answer")).to_contain_text("nightly rate")
        submit("$320")
        expect(page.locator("#answer")).to_contain_text("Accounts Payable before booking")
        page.reload()
        expect(page.locator("#answer")).to_contain_text("Navan Expense")
        with page.expect_popup() as popup:
            page.locator("#sources a").first.click()
        expect(popup.value.locator("main")).to_contain_text("$300")
        popup.value.close()
        submit("Correction: the conference rate is $290 per night with tax, below Navan.")
        expect(page.locator("#answer")).to_contain_text("meets the listed rate condition")
        page.get_by_role("button", name="Start a new question").click()
        expect(page.locator("#result")).to_be_hidden()
        return {
            "chromium": browser.version,
            "checks": [
                "OIDC sign-in",
                "English question",
                "clarification",
                "receipt after reload",
                "open source",
                "correct prior quote",
                "new question",
            ],
        }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    cli.add_argument("--chromium")
    args = cli.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium)
        try:
            report = exercise(browser)
        finally:
            browser.close()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(report)
