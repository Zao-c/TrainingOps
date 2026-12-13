# -*- coding: utf-8 -*-
"""可用 Playwright 时的一键验收入口（供 Codex 复验使用）。

依次点击预约、审批、看板问数和预约明细，并核对同一笔预约。
请使用新建的本地演示库。

前置：pip install playwright && playwright install chromium
用法：python scripts/demo_browser_e2e.py --base http://127.0.0.1:8765
"""
from __future__ import annotations

import argparse
import json
import sys
from urllib.parse import urlsplit
from uuid import uuid4


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8765")
    ap.add_argument("--headed", action="store_true")
    a = ap.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright not installed; run:"
              "  pip install playwright && playwright install chromium",
              flush=True)
        return 2

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not a.headed)
        page = browser.new_page()
        page.set_default_timeout(10000)

        def click_response(control, path):
            with page.expect_response(lambda response: urlsplit(response.url).path == path) as pending:
                control.click()
            response = pending.value
            if response.status != 200:
                raise RuntimeError(f"{path} returned HTTP {response.status}")
            return response.json()

        try:
            page.goto(a.base + "/", wait_until="domcontentloaded")
            page.locator("#thread").fill(f"ui-{uuid4().hex}")
            proposal = click_response(
                page.get_by_role("button", name="预览困难记录"), "/api/agent/turn"
            )
            if (proposal.get("interrupt_value") or {}).get("kind") != "HUMAN_CONFIRM_REQUIRED":
                raise RuntimeError("student difficulty did not require confirmation")
            page.get_by_text("等待确认 · 尚未保存", exact=False).wait_for()
            confirmed = click_response(
                page.get_by_role("button", name="确认保存", exact=True), "/api/agent/turn"
            )
            if not confirmed.get("created") or not confirmed.get("readback_found"):
                raise RuntimeError("confirmed difficulty was not saved and read back")
            page.locator("#feedback").get_by_text("已由学生提交", exact=False).wait_for()

            page.get_by_role("link", name="预约设备", exact=True).click()
            page.locator("#sec-7").wait_for()
            page.locator("#ts7").fill("2027-04-05")
            booking = click_response(
                page.locator("[data-act=book]"), "/api/booking/resource_create"
            )["result"]
            booking_id = booking["record_id"]
            if booking["status"] != "pending" or not booking_id:
                raise RuntimeError("student booking did not enter pending state")
            page.locator("#receipt7").get_by_text("等待教师审批", exact=False).wait_for()

            page.get_by_role("link", name="去教师工作台审批").click()
            approval = click_response(
                page.get_by_role("button", name=f"通过预约 {booking_id}", exact=True),
                "/api/booking/approve",
            )["result"]
            if approval["status"] != "approved":
                raise RuntimeError("teacher approval did not enter approved state")
            page.get_by_text(f"已通过预约 {booking_id}。", exact=True).wait_for()

            page.get_by_role("link", name="运营看板", exact=True).click()
            page.wait_for_url("**/ops")
            page.locator("#cards .card").first.wait_for()
            page.locator("#askInput").fill("这个班预约几笔、实际使用几次")
            answer = click_response(page.locator("#askBtn"), "/api/teacher/ops/ask")
            if answer["kind"] != "answered":
                raise RuntimeError("dashboard did not answer the booking question")
            click_response(
                page.locator("#askOut").get_by_role("button", name="预约明细", exact=True),
                "/api/teacher/ops/equipment/bookings",
            )
            row = page.locator("#askDetail tr").filter(has_text=booking_id)
            row.get_by_text("2027-04-05", exact=True).wait_for()
            row.get_by_text("14:00–16:00", exact=True).wait_for()
            row.get_by_text("已通过", exact=True).wait_for()
            print(json.dumps({
                "student_difficulty_saved": True,
                "booking_id": booking_id,
                "booking_status": booking["status"],
                "approval_status": approval["status"],
                "metrics": answer["blocks"][0]["numbers"],
                "found_in_drilldown": True,
            }, ensure_ascii=False, indent=2))
        finally:
            browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
