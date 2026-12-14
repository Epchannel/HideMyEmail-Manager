import datetime
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from hidemyemail_generator.inbox import connect_db, insert_message, upsert_address
from hidemyemail_generator.web_server import (
    DEFAULT_COOLDOWN_SECONDS,
    RETRY_COOLDOWN_SECONDS,
    _compute_rate_limit_wait,
    create_app,
)


class WebServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.db_file = str(root / "test.db")
        self.cookie_file = str(root / "cookies.txt")
        self.inbox_config_file = str(root / "inbox_config.json")
        self.output_file = str(root / "emails.txt")

        conn = connect_db(self.db_file)
        try:
            upsert_address(
                conn,
                email="alpha@icloud.com",
                label="Shop",
                state="unused",
                source="icloud",
                is_active=True,
            )
            upsert_address(
                conn,
                email="beta@icloud.com",
                label="Dev",
                state="used",
                source="web",
                is_active=False,
            )
            insert_message(
                conn,
                {
                    "account_key": "u@imap/INBOX",
                    "folder": "INBOX",
                    "uid": "101",
                    "sender": "noreply@example.com",
                    "recipients": "alpha@icloud.com",
                    "hme_address": "alpha@icloud.com",
                    "subject": "Verification Code",
                    "code": "482910",
                    "body_preview": "Your verification code is 482910",
                    "body_text": "Hello,\nYour verification code is 482910.\nOr click https://example.com/verify?token=abc123def456\nExpires in 10 minutes.",
                    "body_html": "<html><body><p>Your code is <b>482910</b></p><a href=\"https://example.com/verify?token=abc123def456\">Verify</a></body></html>",
                    "received_at": "2026-12-14T00:00:00+00:00",
                    "created_at": "2026-12-14T00:00:00+00:00",
                },
            )
        finally:
            conn.close()

        app = create_app(
            cookie_file=self.cookie_file,
            db_file=self.db_file,
            inbox_config_file=self.inbox_config_file,
            output_file=self.output_file,
            region="global",
        )
        self.server = TestServer(app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmpdir.cleanup()

    async def test_index_and_status(self):
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        self.assertIn("HideMyEmail Manager", text)

        status_resp = await self.client.get("/api/status")
        self.assertEqual(status_resp.status, 200)
        data = await status_resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["counts"]["total"], 2)
        self.assertEqual(data["counts"]["unused"], 1)
        self.assertEqual(data["counts"]["used"], 1)
        self.assertEqual(data["counts"]["unread_messages"], 1)
        self.assertEqual(data["counts"]["codes_count"], 1)

    async def test_addresses_filter_and_patch_state(self):
        resp = await self.client.get("/api/addresses?state=unused")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(len(data["addresses"]), 1)
        self.assertEqual(data["addresses"][0]["email"], "alpha@icloud.com")

        patch_resp = await self.client.patch(
            "/api/addresses/alpha@icloud.com", json={"state": "used"}
        )
        self.assertEqual(patch_resp.status, 200)
        patched = await patch_resp.json()
        self.assertTrue(patched["ok"])
        self.assertEqual(patched["address"]["state"], "used")
        self.assertEqual(patched["counts"]["used"], 2)

    async def test_inbox_config_hides_password(self):
        save_resp = await self.client.post(
            "/api/inbox/config",
            json={
                "host": "imap.example.com",
                "port": 993,
                "username": "user@example.com",
                "password": "super-secret-password",
                "folder": "INBOX",
                "use_ssl": True,
                "test": False,
            },
        )
        self.assertEqual(save_resp.status, 200)

        get_resp = await self.client.get("/api/inbox/config")
        self.assertEqual(get_resp.status, 200)
        data = await get_resp.json()
        self.assertTrue(data["configured"])
        self.assertTrue(data["config"]["has_password"])
        self.assertNotIn("password", data["config"])

    async def test_cloudflare_worker_config_hides_token(self):
        save_resp = await self.client.post(
            "/api/inbox/config",
            json={
                "provider": "cloudflare_worker",
                "worker_url": "https://hme-mail-worker.example.workers.dev",
                "worker_token": "secret-worker-token",
                "receiving_address": "hidemyemail@hnquan.com",
                "test": False,
            },
        )
        self.assertEqual(save_resp.status, 200)

        get_resp = await self.client.get("/api/inbox/config")
        self.assertEqual(get_resp.status, 200)
        data = await get_resp.json()
        self.assertEqual(data["provider"], "cloudflare_worker")
        self.assertTrue(data["config"]["has_token"])
        self.assertNotIn("worker_token", data["config"])

    async def test_messages_and_mark_read(self):
        resp = await self.client.get("/api/inbox/messages?only_codes=1&only_unread=1")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(len(data["messages"]), 1)
        self.assertEqual(data["messages"][0]["code"], "482910")

        read_resp = await self.client.post("/api/inbox/messages/read", json={"all": True})
        self.assertEqual(read_resp.status, 200)
        read_data = await read_resp.json()
        self.assertEqual(read_data["updated"], 1)
        self.assertEqual(read_data["unread_count"], 0)

    async def test_export_csv(self):
        resp = await self.client.get("/api/export/addresses.csv")
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertIn("alpha@icloud.com", body)
        self.assertIn("beta@icloud.com", body)

        msg_resp = await self.client.get("/api/export/messages.csv")
        self.assertEqual(msg_resp.status, 200)
        msg_body = await msg_resp.text()
        self.assertIn("482910", msg_body)

    async def test_rejects_cross_origin_mutations(self):
        resp = await self.client.post(
            "/api/inbox/messages/read",
            json={"all": True},
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(resp.status, 403)

    async def test_read_full_message_latest_and_delete(self):
        latest_resp = await self.client.get(
            "/api/mail/latest?hme=alpha@icloud.com&only_code=1"
        )
        self.assertEqual(latest_resp.status, 200)
        latest = await latest_resp.json()
        self.assertTrue(latest["found"])
        self.assertEqual(latest["code"], "482910")
        self.assertIn("<b>482910</b>", latest["message"]["body_html"])
        msg_id = latest["message"]["id"]

        by_addr = await self.client.get("/api/mail/alpha@icloud.com?include_body=1")
        self.assertEqual(by_addr.status, 200)
        by_addr_data = await by_addr.json()
        self.assertEqual(by_addr_data["count"], 1)
        self.assertIn("Expires in 10 minutes.", by_addr_data["messages"][0]["body_text"])

        detail_resp = await self.client.get(f"/api/inbox/messages/{msg_id}?mark_read=1")
        self.assertEqual(detail_resp.status, 200)
        detail = await detail_resp.json()
        self.assertTrue(detail["message"]["is_read"])
        self.assertEqual(detail["unread_count"], 0)

        del_resp = await self.client.delete(f"/api/inbox/messages/{msg_id}")
        self.assertEqual(del_resp.status, 200)
        self.assertTrue((await del_resp.json())["deleted"])

        missing_resp = await self.client.get(f"/api/inbox/messages/{msg_id}")
        self.assertEqual(missing_resp.status, 404)

    async def test_pick_unused_bulk_and_verify_url(self):
        # Verify mail_count badge & verify_url extraction
        addr_resp = await self.client.get("/api/addresses?state=unused")
        addr_data = await addr_resp.json()
        self.assertEqual(addr_data["addresses"][0]["mail_count"], 1)
        self.assertEqual(addr_data["addresses"][0]["unread_mail_count"], 1)

        latest = await (await self.client.get("/api/mail/latest?hme=alpha@icloud.com")).json()
        self.assertEqual(
            latest["message"]["verify_url"],
            "https://example.com/verify?token=abc123def456",
        )

        # Quick Pick unused -> marks used
        pick_resp = await self.client.post("/api/addresses/pick", json={"mark_used": True})
        pick_data = await pick_resp.json()
        self.assertTrue(pick_data["found"])
        self.assertEqual(pick_data["email"], "alpha@icloud.com")
        self.assertEqual(pick_data["counts"]["unused"], 0)

        # Bulk mark back to unused
        bulk_resp = await self.client.post(
            "/api/addresses/bulk",
            json={
                "emails": ["alpha@icloud.com", "beta@icloud.com"],
                "action": "mark_state",
                "state": "unused",
            },
        )
        bulk_data = await bulk_resp.json()
        self.assertEqual(bulk_data["updated"], 2)
        self.assertEqual(bulk_data["counts"]["unused"], 2)

    async def test_multi_account_pagination_export_txt_and_delete(self):
        # Multi-account create (without cookie), list, switch, delete
        create_resp = await self.client.post(
            "/api/accounts",
            json={"name": "iCloud Phụ", "region": "global", "capture": False},
        )
        self.assertEqual(create_resp.status, 200)
        created = await create_resp.json()
        acc_id = created["account"]["id"]
        self.assertTrue(created["account"]["is_active"])

        list_acc = await (await self.client.get("/api/accounts")).json()
        self.assertEqual(len(list_acc["accounts"]), 2)
        self.assertEqual(list_acc["active_account_id"], acc_id)

        switch_back = await self.client.post(
            "/api/accounts/switch", json={"id": "default"}
        )
        self.assertEqual(switch_back.status, 200)
        self.assertEqual((await switch_back.json())["active_account_id"], "default")

        del_acc = await self.client.delete(f"/api/accounts/{acc_id}")
        self.assertEqual(del_acc.status, 200)

        # Pagination + Export TXT
        page_resp = await self.client.get("/api/addresses?limit=1&offset=1")
        page_data = await page_resp.json()
        self.assertEqual(page_data["total_filtered"], 2)
        self.assertEqual(len(page_data["addresses"]), 1)

        txt_resp = await self.client.get("/api/export/addresses.txt?state=unused")
        self.assertEqual(txt_resp.status, 200)
        txt_body = await txt_resp.text()
        self.assertEqual(txt_body.strip(), "alpha@icloud.com")

        txt_time_resp = await self.client.get(
            "/api/export/addresses.txt?state=unused&include_time=1"
        )
        self.assertEqual(txt_time_resp.status, 200)
        txt_time_body = await txt_time_resp.text()
        self.assertIn("alpha@icloud.com | ", txt_time_body)

        # Delete local address
        del_addr = await self.client.delete("/api/addresses/beta@icloud.com?local_only=1")
        self.assertEqual(del_addr.status, 200)
        self.assertEqual((await del_addr.json())["counts"]["total"], 1)

    async def test_dynamic_cooldown_based_on_latest_email(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect_db(str(Path(tmp) / "cd.db"))
            try:
                now = datetime.datetime(2026, 12, 14, 12, 0, 0, tzinfo=datetime.timezone.utc)

                # Empty DB -> fallback full cooldown (62m)
                wait_empty, _ = _compute_rate_limit_wait(conn, 1, now=now)
                self.assertEqual(wait_empty, DEFAULT_COOLDOWN_SECONDS)

                # Latest email created 25 minutes ago -> should wait ~37 minutes (62 - 25)
                recent = (now - datetime.timedelta(minutes=25)).isoformat()
                upsert_address(conn, "recent@icloud.com", created_at=recent)
                wait_recent, msg = _compute_rate_limit_wait(conn, 1, now=now)
                self.assertEqual(wait_recent, 37 * 60)
                self.assertIn("1h sau mail gần nhất", msg)

                # Consecutive rate limit -> short 3-minute retry
                wait_retry, _ = _compute_rate_limit_wait(conn, 2, now=now)
                self.assertEqual(wait_retry, RETRY_COOLDOWN_SECONDS)

                # Per-account isolation: acc2 has no emails yet -> independent of default
                wait_acc2, _ = _compute_rate_limit_wait(
                    conn, 1, now=now, account_id="acc2"
                )
                self.assertEqual(wait_acc2, DEFAULT_COOLDOWN_SECONDS)
            finally:
                conn.close()

    async def test_multi_account_matrix_isolation_and_auto_rotate_batch(self):
        # Create second account with receiving address
        res = await self.client.post(
            "/api/accounts",
            json={
                "name": "iCloud 2",
                "region": "global",
                "receiving_address": "hme2@hnquan.com",
                "capture": False,
            },
        )
        self.assertEqual(res.status, 200)
        acc2_id = (await res.json())["account"]["id"]

        # Seed an address belonging to acc2
        conn = connect_db(self.db_file)
        try:
            upsert_address(
                conn,
                email="gamma@icloud.com",
                label="Acc2Label",
                state="unused",
                source="web",
                account_id=acc2_id,
            )
        finally:
            conn.close()

        # Filter addresses by account_id
        acc2_addrs = await (
            await self.client.get(f"/api/addresses?account_id={acc2_id}")
        ).json()
        self.assertEqual(acc2_addrs["total_filtered"], 1)
        self.assertEqual(acc2_addrs["addresses"][0]["email"], "gamma@icloud.com")
        self.assertEqual(acc2_addrs["addresses"][0]["account_name"], "iCloud 2")

        # Account Matrix shows separate counts & receiving_address
        matrix = await (await self.client.get("/api/accounts/matrix")).json()
        self.assertTrue(matrix["ok"])
        by_id = {a["id"]: a for a in matrix["accounts"]}
        self.assertEqual(by_id["default"]["address_count"], 2)
        self.assertEqual(by_id[acc2_id]["address_count"], 1)
        self.assertEqual(by_id[acc2_id]["receiving_address"], "hme2@hnquan.com")

        # Create Auto-Rotate batch (account_id="auto")
        batch_res = await self.client.post(
            "/api/batches",
            json={
                "label": "pool-{n}",
                "target": 5,
                "interval_seconds": 5,
                "account_id": "auto",
            },
        )
        self.assertEqual(batch_res.status, 200)
        batch = (await batch_res.json())["batch"]
        self.assertEqual(batch["account_id"], "auto")
        self.assertIn("Auto-Rotate", batch["account_name"])
        # Cleanly stop the background batch worker before tearDown
        await self.client.post(f"/api/batches/{batch['id']}/stop")


if __name__ == "__main__":
    unittest.main()
