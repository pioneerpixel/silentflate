import json
import os
import unittest

from silentflate import notify

from fakes import Harness, SECRET, fixture, page

URL = "https://hooks.example.test/in"
DEARER = fixture("pricing.html").replace("$3.00", "$3.50")


class NotifyTest(unittest.TestCase):
    def test_signature_vector(self):
        """The example published with Standard Webhooks."""
        key = notify.secret_bytes(SECRET)
        signature = notify.sign(key, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330,
                                b'{"test": 2432232314}')
        self.assertEqual(signature, "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=")

    def test_secret_checks(self):
        for bad in ("abc", "whsec_!!!", "whsec_c2hvcnQ=", ""):
            with self.assertRaises(ValueError):
                notify.secret_bytes(bad)
        with self.assertRaises(ValueError):
            notify.load_secret("", {})

    def test_secret_file_mode(self):
        # SPEC 12.1 asks for mode 0600; a file others can read is refused.
        for mode, ok in ((0o100600, True), (0o100400, True), (0o100640, False),
                         (0o100644, False), (0o100604, False)):
            problem = notify.secret_mode_problem(mode, platform="posix")
            self.assertEqual(problem is None, ok, oct(mode))
        self.assertIsNone(notify.secret_mode_problem(0o100644, platform="nt"))  # no mode bits
        h = Harness(self)
        path = h.dir / "webhook.secret"
        path.write_text(SECRET + "\n", encoding="ascii")
        os.chmod(path, 0o600)
        self.assertEqual(notify.load_secret(path, {}), notify.secret_bytes(SECRET))
        os.chmod(path, 0o644)
        if os.name == "nt":
            self.assertEqual(notify.load_secret(path, {}), notify.secret_bytes(SECRET))
        else:
            with self.assertRaisesRegex(ValueError, "chmod 600"):
                notify.load_secret(path, {})

    def queue(self, h, has_url, msg="msg_a"):
        h.db.batch([notify.enqueue_statement(msg, "value.changed", {"n": 1}, h.clock.now(),
                                             has_url)])

    def deliver(self, h, url=URL, rng=lambda: 0.5):
        notify.deliver(h.db, h.clock, h.poster, url, notify.secret_bytes(SECRET), rng)

    def message(self, h, msg="msg_a"):
        return h.rows("SELECT * FROM outbox WHERE msg_id = ?", (msg,))[0]

    def test_outbox(self):
        h = Harness(self)
        self.queue(h, has_url=False)
        h.clock.advance(hours=48)
        self.deliver(h, url="")
        self.assertEqual((self.message(h)["state"], h.poster.posts), ("HELD", []))

        self.deliver(h)                               # a URL appears: younger than 72 h
        self.assertEqual(self.message(h)["state"], "DELIVERED")
        url, headers, body = h.poster.posts[0]
        stamp = int(h.clock.now().timestamp())
        self.assertEqual((url, headers["webhook-id"], headers["webhook-timestamp"]),
                         (URL, "msg_a", str(stamp)))
        self.assertEqual(headers["webhook-signature"],
                         notify.sign(notify.secret_bytes(SECRET), "msg_a", stamp, body))
        self.assertEqual(set(json.loads(body)), {"type", "timestamp", "data"})

        self.queue(h, has_url=False, msg="msg_old")
        h.clock.advance(hours=73)                     # HELD does not age into DEAD
        self.deliver(h)
        self.assertEqual(self.message(h, "msg_old")["state"], "HELD")

    def test_backoff_and_death(self):
        h = Harness(self)
        self.queue(h, has_url=True)
        h.poster.replies = [(500, b""), OSError("down")] + [(302, b"")] * 40
        start = h.clock.now()
        for expected in (300, 1800, 7200, 18000, 36000, 36000):
            with self.assertLogs("silentflate", "WARNING"):
                self.deliver(h)
            row = self.message(h)
            wait = (notify.parse_iso(row["next_attempt_at"]) - h.clock.now()).total_seconds()
            self.assertEqual(wait, expected)
            sent = len(h.poster.posts)
            h.clock.advance(seconds=expected - 1)
            self.deliver(h)
            self.assertEqual(len(h.poster.posts), sent)    # not due yet
            h.clock.advance(seconds=1)
        h.clock.moment = start
        h.clock.advance(hours=72)
        sent = len(h.poster.posts)
        with self.assertLogs("silentflate", "WARNING"):
            self.deliver(h)
        self.assertEqual((self.message(h)["state"], len(h.poster.posts)), ("DEAD", sent + 1))
        self.deliver(h)                                    # dead: no more attempts
        self.assertEqual(len(h.poster.posts), sent + 1)

    def test_message_is_tried_before_it_dies(self):
        """Age alone does not kill a message: it may have aged while nothing could be sent."""
        # The secret was unusable for 73 hours after the message was queued.
        h = Harness(self, webhook={"url": URL})
        h.run(page())
        env, h.deps.env = h.deps.env, {}
        with self.assertLogs("silentflate", "ERROR"):
            self.assertEqual(h.run(page(DEARER), page(DEARER)), 1)
        self.assertEqual(notify.counts(h.db)["PENDING"], 1)
        h.deps.env = env
        self.assertEqual(h.run(page(DEARER), hours=73), 0)
        self.assertEqual((notify.counts(h.db)["DELIVERED"], len(h.poster.posts)), (1, 1))

        # One failure, then the box was off for three days.
        h = Harness(self)
        self.queue(h, has_url=True)
        h.poster.replies = [OSError("down")]
        with self.assertLogs("silentflate", "WARNING"):
            self.deliver(h)
        h.clock.advance(hours=73)
        self.deliver(h)
        self.assertEqual((self.message(h)["state"], self.message(h)["attempts"]),
                         ("DELIVERED", 2))

    def test_pass_stops_on_network_failure(self):
        # 2027-01-01 alone queues about 70 messages. With the receiver down, one timeout
        # ends the pass instead of 70 timeouts of 15 s under the run lock.
        ids = [f"msg_{i:02d}" for i in range(70)]
        for failure in (OSError("down"), TimeoutError("timed out")):
            h = Harness(self)
            for msg in ids:
                self.queue(h, has_url=True, msg=msg)
            queued = self.message(h, ids[1])["next_attempt_at"]
            h.poster.replies = [failure]
            with self.assertLogs("silentflate", "WARNING") as logs:
                self.deliver(h)
            self.assertEqual(len(h.poster.posts), 1)
            self.assertIn("69 due message(s) left", logs.output[-1])
            first = self.message(h, ids[0])
            self.assertEqual((first["attempts"], first["last_status"], first["state"]),
                             (1, type(failure).__name__, "PENDING"))
            wait = notify.parse_iso(first["next_attempt_at"]) - h.clock.now()
            self.assertEqual(wait.total_seconds(), 300)       # its normal backoff
            for msg in ids[1:]:                               # untouched
                row = self.message(h, msg)
                self.assertEqual((row["attempts"], row["last_status"], row["next_attempt_at"]),
                                 (0, None, queued))
            self.deliver(h)                                   # receiver back: the rest go out
            self.assertEqual(len(h.poster.posts), 70)
            self.assertEqual(notify.counts(h.db)["DELIVERED"], 69)

    def test_pass_goes_on_after_http_errors(self):
        h = Harness(self)
        for msg in ("msg_a", "msg_b", "msg_c"):
            self.queue(h, has_url=True, msg=msg)
        h.poster.replies = [(500, b""), (404, b"")]
        with self.assertLogs("silentflate", "WARNING"):
            self.deliver(h)
        self.assertEqual(len(h.poster.posts), 3)              # the receiver answered each time
        self.assertEqual([self.message(h, m)["state"] for m in ("msg_a", "msg_b", "msg_c")],
                         ["PENDING", "PENDING", "DELIVERED"])

    def test_jitter_is_twenty_percent(self):
        for draw, expected in ((0.0, 240), (1.0, 360)):
            h = Harness(self)
            self.queue(h, has_url=True)
            h.poster.replies = [(500, b"")]
            with self.assertLogs("silentflate", "WARNING"):
                self.deliver(h, rng=lambda: draw)
            wait = notify.parse_iso(self.message(h)["next_attempt_at"]) - h.clock.now()
            self.assertEqual(wait.total_seconds(), expected)

    def test_replay_keeps_the_message_id(self):
        h = Harness(self)
        self.queue(h, has_url=False)
        h.clock.advance(hours=100)
        self.assertEqual(notify.requeue(h.db, h.clock, since="2026-12-20T00:00:00Z"), 1)
        self.deliver(h)
        self.assertEqual(notify.requeue(h.db, h.clock, change_id="a"), 1)
        self.deliver(h)
        self.assertEqual([p[1]["webhook-id"] for p in h.poster.posts], ["msg_a", "msg_a"])
        self.assertEqual(notify.requeue(h.db, h.clock, change_id="nope"), 0)

    def test_replay_sends_the_stored_payload(self):
        """SPEC 12.1: `tiers` is as of queue time, and absent from messages queued before it
        existed; a replay changes nothing in the payload."""
        h = Harness(self, webhook={"url": URL})
        h.run(page())
        h.run(page(DEARER), page(DEARER))
        h.db.batch([("UPDATE outbox SET payload = json_remove(payload, '$.data.tiers')", ())])
        stored = h.rows("SELECT payload FROM outbox")[0]["payload"]
        notify.requeue(h.db, h.clock, since="2026-12-20T00:00:00Z")
        self.deliver(h)
        self.assertEqual(h.poster.posts[-1][2].decode("utf-8"), stored)
        self.assertNotIn("tiers", stored)

    def test_pipeline_holds_then_delivers_and_exits_1_on_dead(self):
        held = Harness(self)
        held.run(page())
        held.run(page(DEARER), page(DEARER))
        self.assertEqual(notify.counts(held.db)["HELD"], 1)
        self.assertEqual(held.poster.posts, [])

        h = Harness(self, webhook={"url": URL})
        h.run(page())
        h.poster.replies = [(500, b"")] * 10
        with self.assertLogs("silentflate", "WARNING"):
            self.assertEqual(h.run(page(DEARER), page(DEARER)), 0)
        with self.assertLogs("silentflate", "WARNING"):
            self.assertEqual(h.run(page(DEARER), hours=80), 1)
        self.assertEqual(notify.counts(h.db)["DEAD"], 1)


if __name__ == "__main__":
    unittest.main()
