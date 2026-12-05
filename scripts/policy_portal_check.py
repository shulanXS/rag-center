"""Check the real demo portal, OIDC and API in Chromium with transport fault injection."""

import argparse
import json
from datetime import UTC, date, datetime
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE = "http://127.0.0.1:18765"
SLOT = "policy-question-receipt"


def sign_in(context, name, *, base_url=BASE):
    page = context.new_page()
    page.goto(base_url)
    page.locator("#login").click()
    page.locator('input[name="username"]').fill(name)
    page.locator('input[name="password"]').fill("demo-" + name + "-only")
    page.locator('input[type="submit"],button[type="submit"]').first.click()
    expect(page.locator("#ask")).to_be_visible()
    return page


def exercise(browser, business_date):
    employee = browser.new_context()
    page = sign_in(employee, "employee")
    posts, poll_failures = [], []
    drop_ack = True

    def submit(route):
        nonlocal drop_ack
        response = route.fetch()
        assert response.status == 202, response.status
        posts.append((route.request.headers["idempotency-key"], response.json()["id"]))
        if drop_ack:
            drop_ack = False
            route.abort("failed")
        else:
            route.fulfill(response=response)
        response.dispose()

    def poll(route):
        if not poll_failures:
            poll_failures.append(503)
            route.fulfill(status=503, content_type="application/json", body="{}")
        else:
            route.continue_()

    page.route("**/api/questions", submit)
    page.route("**/api/questions/*", poll)
    page.locator("#question").fill("我去上海出差，住宿标准是多少？")
    page.locator("#grade").fill("P2")
    page.locator("#day").fill(business_date)
    page.locator("#ask").evaluate("form => {form.requestSubmit(); form.requestSubmit()}")
    expect(page.locator("#sources a").first).to_be_visible(timeout=45000)
    assert len(posts) == 2 and posts[0] == posts[1] and poll_failures == [503]
    key, job = posts[0]
    assert page.evaluate("Object.values(sessionStorage)") == [key]
    with page.expect_response(lambda r: "/api/question-receipts" in r.url) as restored:
        page.reload()
    assert restored.value.json() == {"id": job}
    expect(page.locator("#sources a").first).to_be_visible(timeout=30000)
    assert len(posts) == 2

    # Reload after the server commits, before JavaScript receives a single valid acknowledgment.
    drop_ack = True
    page.locator("#question").fill("上海出差的住宿标准是多少？")
    page.locator("#grade").fill("P2")
    page.locator("#day").fill(business_date)
    with page.expect_event("requestfailed", predicate=lambda r: r.url == BASE + "/api/questions"):
        page.locator("#ask").evaluate("form => form.requestSubmit()")
    with page.expect_response(lambda r: "/api/question-receipts" in r.url) as recovered:
        page.reload()
    assert len(posts) == 3 and posts[2][0] != key and posts[2][1] != job
    assert recovered.value.json() == {"id": posts[2][1]}
    expect(page.locator("#sources a").first).to_be_visible(timeout=30000)
    assert len(posts) == 3

    hr = browser.new_context()
    other = sign_in(hr, "hr")
    other.evaluate("([slot,key]) => sessionStorage.setItem(slot,key)", [SLOT, key])
    with other.expect_response(lambda r: "/api/question-receipts" in r.url) as denied:
        other.reload()
    other_status = denied.value.status
    assert other_status == 404
    expect(other.locator("#answer")).to_contain_text("没有可恢复的查询")
    assert other.locator("#sources a").count() == 0
    assert other.evaluate("Object.values(sessionStorage)") == []
    # Retain the previous opaque cookie in memory to verify server-side invalidation.
    former = next(c["value"] for c in employee.cookies() if c["name"] == "policy_session")
    with page.expect_response(lambda r: r.url == BASE + "/auth/logout") as logged_out:
        page.locator("#logout button").click()
    assert logged_out.value.status == 303
    expect(page.locator("#login")).to_be_visible()
    assert (
        employee.request.get(
            BASE + "/api/me", headers={"Cookie": "policy_session=" + former}
        ).status
        == 401
    )
    assert page.evaluate("Object.values(sessionStorage)") == []
    employee.close()
    hr.close()
    return {
        "business_date": business_date,
        "dropped_first_ack": True,
        "same_key_and_job_on_replay": True,
        "concurrent_form_submissions": 2,
        "transient_poll_status": poll_failures[0],
        "refresh_after_ack_reposted": False,
        "refresh_before_ack_reposted": False,
        "foreign_receipt_status": other_status,
        "logout_cleared_receipt": True,
        "previous_session_after_logout": 401,
        "session_storage_values": ["opaque_receipt_uuid"],
        "physical_posts": len(posts),
        "distinct_job_ids": len({ident for _, ident in posts}),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--chromium", help="Optional path to an installed Chromium executable")
    parser.add_argument(
        "--business-date", type=date.fromisoformat, default=datetime.now(UTC).date()
    )
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium)
        try:
            report = {
                "chromium_version": browser.version,
                **exercise(browser, args.business_date.isoformat()),
            }
        finally:
            browser.close()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
