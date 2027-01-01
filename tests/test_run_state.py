"""The claim gate, the throttle and the webhook - the daemon half of 1.0.

The rule these all exist around: nothing here may ever reach a job that is
already encoding. A window that closes drains, a Stop drains, and a webhook that
cannot be delivered is a log line and not a failed conversion.
"""

import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

# main reads CONFIG_DIR at import time to place its database.
_TMP = tempfile.mkdtemp(prefix="transcodearr-run-")
os.environ.setdefault("CONFIG_DIR", _TMP)
os.environ.setdefault("TRASH_DIR", os.path.join(_TMP, "trash"))

import core  # noqa: E402
import main  # noqa: E402
import store  # noqa: E402


class LoopStop(BaseException):
    """Ends worker_loop at the sleep it would take next.

    Not an Exception on purpose: worker_loop catches Exception so that one lost
    database race cannot kill the only worker thread, and a test sentinel it
    swallowed would spin the loop forever instead of failing.
    """


class _StopAtSleep:
    """main's `time`, with a sleep that ends the loop after one pass."""

    def __getattr__(self, name):
        return getattr(time, name)

    def sleep(self, _seconds):
        raise LoopStop


class RunStateCase(unittest.TestCase):
    def setUp(self):
        main.init_db()
        conn = main.db()
        conn.execute("DELETE FROM jobs")
        conn.execute("DELETE FROM settings")
        conn.commit()
        self.addCleanup(setattr, main, "RUN_STATE", main.RUN_STATE)
        self.addCleanup(setattr, main, "_announced", main._announced)

    def at(self, minutes):
        """Pin the container's local clock to one minute of the day."""
        p = mock.patch.object(main, "local_clock", lambda: (minutes, "%02d:%02d TEST" % divmod(minutes, 60)))
        p.start()
        self.addCleanup(p.stop)

    def worker_pass(self):
        """Run the real worker_loop until it would sleep. Returns what it claimed.

        The loop itself rather than a copy of its query, because the gate is a
        line inside it and a test that re-implemented the claim would keep
        passing after somebody moved that line.
        """
        claimed = []
        with mock.patch.object(main, "time", _StopAtSleep()), \
                mock.patch.object(main, "process", claimed.append):
            with self.assertRaises(LoopStop):
                main.worker_loop()
        return claimed

    def state(self, job_id):
        return main.db().execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0]


class TheGate(RunStateCase):
    def test_a_manual_stop_refuses_new_work_and_says_so(self):
        allowed, why = main.set_run_state(False)
        self.assertFalse(allowed)
        self.assertIn("Start", why)
        # The one thing an operator must not have to guess at: a growing queue
        # on a stopped box is the design, not a fault.
        self.assertIn("queueing", why)
        self.assertTrue(main.set_run_state(True)[0])

    def test_a_window_that_spans_midnight_is_open_across_midnight(self):
        store.save_settings(main.db(), {"convert_window": "22:00-06:00"})
        for minute, expected in ((22 * 60, True), (23 * 60 + 59, True), (0, True),
                                 (5 * 60 + 59, True), (6 * 60, False), (14 * 60, False)):
            self.at(minute)
            self.assertEqual(main.may_claim()[0], expected, minute)

    def test_a_shut_window_counts_down_and_shows_the_local_time(self):
        store.save_settings(main.db(), {"convert_window": "22:00-06:00"})
        self.at(18 * 60 + 30)
        allowed, why = main.may_claim()
        self.assertFalse(allowed)
        self.assertIn("22:00-06:00", why)
        self.assertIn("3h 30m", why)
        # The zone travels with the time or the four-hour error stays invisible.
        self.assertIn("18:30 TEST", why)

    def test_a_stop_beats_an_open_window(self):
        store.save_settings(main.db(), {"convert_window": "22:00-06:00"})
        self.at(23 * 60)
        main.set_run_state(False)
        self.assertFalse(main.may_claim()[0])

    def test_no_window_means_always(self):
        self.at(3 * 60)
        self.assertEqual(main.may_claim(), (True, "converting"))

    def test_a_transition_is_logged_once_and_not_once_per_loop(self):
        store.save_settings(main.db(), {"convert_window": "22:00-06:00"})
        self.at(18 * 60)
        with self.assertLogs(main.log, level="INFO") as logged:
            for _ in range(5):
                main.may_claim()
            self.at(22 * 60)
            for _ in range(5):
                main.may_claim()
        # Two events, ten calls. A line per call is what buries the events.
        self.assertEqual(len(logged.output), 2, logged.output)
        self.assertIn("outside the convert window", logged.output[0])
        self.assertIn("converting", logged.output[1])


class RecordingProc:
    """Enough of Popen to record the call that pausing must never make."""

    def __init__(self):
        self.signals = []

    def terminate(self):
        self.signals.append("terminate")

    def kill(self):
        self.signals.append("kill")


class Drain(RunStateCase):
    """Pausing gates the CLAIM. A 40GB remux at 90% is never thrown away.

    This is the class that exists to fail when somebody "optimizes" Stop into
    stopping: terminating the encode wastes hours of work, leaves a .part file
    for the boot sweep to clean up, and buys nothing on a box that will be
    started again in the morning. The same is true of a window closing, which is
    the one that would happen unattended at 06:00 every day.
    """

    def setUp(self):
        super().setUp()
        with main._jobs_lock:
            main._running.clear()
        self.addCleanup(main._running.clear)

    def encoding(self, job_id="in-flight"):
        """A job in exactly the state worker_loop leaves it in while ffmpeg runs."""
        conn = main.db()
        conn.execute("INSERT INTO jobs (id, path, state, kind, created, started) VALUES (?,?,?,?,?,?)",
                     (job_id, "/media/Movies/.Remux.mkv", "running", "transcode", time.time(), time.time()))
        conn.commit()
        proc = RecordingProc()
        with main._jobs_lock:
            main._running[job_id] = {"cancel": False, "proc": proc}
        return job_id, proc

    def queued(self, job_id="waiting"):
        conn = main.db()
        conn.execute("INSERT INTO jobs (id, path, state, kind, created) VALUES (?,?,?,?,?)",
                     (job_id, "/media/Movies/.Next.mkv", "queued", "transcode", time.time()))
        conn.commit()
        return job_id

    def test_a_manual_stop_never_signals_the_encode_it_finds_running(self):
        job_id, proc = self.encoding()
        allowed, _why = main.set_run_state(False)
        self.assertFalse(allowed)
        self.assertEqual(proc.signals, [], "pausing killed an encode that was already running")
        # The cancel flag is what run_encode reads to decide the ladder is over
        # and the attempt was deliberate. Setting it here would fail the job.
        self.assertFalse(main._running[job_id]["cancel"])
        self.assertEqual(self.state(job_id), "running")

    def test_a_window_closing_mid_encode_does_the_same_nothing(self):
        # 06:00 arrives with nobody watching, which is exactly why this one has
        # to drain rather than stop.
        store.save_settings(main.db(), {"convert_window": "22:00-06:00"})
        job_id, proc = self.encoding()
        self.at(6 * 60)
        self.assertFalse(main.may_claim()[0])
        self.assertEqual(proc.signals, [])
        self.assertEqual(self.state(job_id), "running")

    def test_the_gate_refuses_a_claim_rather_than_reaching_for_cancel(self):
        # The straight-line way to break this is to wire Stop to cancel_running,
        # which is right there and does terminate the process.
        def never(job_id):
            raise AssertionError("pausing canceled a job that was already encoding")

        job_id, _proc = self.encoding()
        with mock.patch.object(main, "cancel_running", never):
            main.set_run_state(False)
            self.assertEqual(self.worker_pass(), [])
        self.assertEqual(self.state(job_id), "running")

    def test_a_paused_worker_claims_nothing_and_the_queue_waits_intact(self):
        job_id = self.queued()
        main.set_run_state(False)
        self.assertEqual(self.worker_pass(), [], "a paused worker took a job")
        self.assertEqual(self.state(job_id), "queued")
        self.assertEqual(main._running, {})
        # Waiting, not lost: the same worker takes it the moment somebody starts.
        main.set_run_state(True)
        claimed = self.worker_pass()
        self.assertEqual([j["id"] for j in claimed], [job_id])
        # The claim is what this test is about, and that is the line above.
        # 'failed' rather than 'running' because process() is mocked out here:
        # it returns without recording anything, and a worker that has stopped
        # working on a job no longer leaves the row claiming to be an encode.
        self.assertEqual(self.state(job_id), "failed")

    def test_a_shut_window_holds_the_claim_and_the_open_one_releases_it(self):
        store.save_settings(main.db(), {"convert_window": "22:00-06:00"})
        job_id = self.queued()
        self.at(12 * 60)
        self.assertEqual(self.worker_pass(), [])
        self.assertEqual(self.state(job_id), "queued")
        self.at(23 * 60)
        self.assertEqual([j["id"] for j in self.worker_pass()], [job_id])


class WatcherKeepsQueueing(RunStateCase):
    """A stopped box with a climbing queue is this working.

    It is also the single most alarming thing this feature does, so it gets a
    test that fails if the watcher is ever put behind the same switch as the
    worker. Queueing costs one SQLite row, and doing it while the window is shut
    is what makes the queue ready the minute the window opens instead of a whole
    scan interval later.
    """

    def setUp(self):
        super().setUp()
        conn = main.db()
        conn.execute("DELETE FROM seen")
        conn.commit()
        self.media = tempfile.mkdtemp(prefix="watch-", dir=_TMP)
        os.makedirs(os.path.join(self.media, "Movies"))
        self.addCleanup(setattr, main, "MEDIA_ROOTS", main.MEDIA_ROOTS)
        main.MEDIA_ROOTS = [self.media]

    def settled_file(self, name):
        """A real file the watcher has already seen at this size, long enough ago."""
        path = os.path.join(self.media, "Movies", name)
        with open(path, "w", encoding="utf-8") as f:
            f.write("a film")
        conn = main.db()
        conn.execute("INSERT OR REPLACE INTO seen (path, size, at) VALUES (?,?,?)",
                     (path, os.path.getsize(path), time.time() - 3600))
        conn.commit()
        return path

    def queued_for(self, path):
        return main.db().execute("SELECT state FROM jobs WHERE path=?", (path,)).fetchone()

    def test_the_queue_is_still_built_while_the_box_is_stopped(self):
        path = self.settled_file(".Movie (2026).mkv")
        main.set_run_state(False)
        main.scan_once()
        row = self.queued_for(path)
        self.assertIsNotNone(row, "the watcher stopped queueing while the box was paused")
        self.assertEqual(row["state"], "queued")
        # Both halves of the sentence in the UI: queued, and not being worked on.
        self.assertFalse(main.may_claim()[0])

    def test_a_file_that_failed_is_not_requeued_until_it_changes(self):
        """Even a forced scan leaves a failed, unchanged file in Failed.

        Seen live: truncated sources failed verification 86 times each, because
        every Check for files re-queued them and hid them from the Failed list.
        """
        path = self.settled_file(".Broken (2026).mkv")
        conn = main.db()
        conn.execute("INSERT INTO jobs (id, path, state, kind, created, finished, error) VALUES "
                     "('j1', ?, 'failed', 'transcode', ?, ?, 'output failed verification: duration mismatch')",
                     (path, time.time(), time.time() + 5))
        conn.commit()
        self.assertEqual(main.scan_once(force=True)["failed_unchanged"], 1)
        self.assertEqual([r["state"] for r in conn.execute("SELECT state FROM jobs WHERE path=?", (path,))],
                         ["failed"])
        # A replacement landing at the path is new work.
        later = time.time() + 60
        os.utime(path, (later, later))
        conn.execute("UPDATE jobs SET finished=? WHERE id='j1'", (later - 30,))
        conn.commit()
        os.utime(path, (later, later))
        self.assertEqual(main.scan_once(force=True)["queued"], 1)

    def test_a_gpu_failure_still_retries(self):
        self.assertFalse(core.failed_on_same_file(core.ENCODER_UNAVAILABLE + " x", 10**12, 0))
        self.assertTrue(core.failed_on_same_file("output lost every audio stream", 100, 50))

    def test_a_shut_window_does_not_stop_the_watcher_either(self):
        store.save_settings(main.db(), {"convert_window": "22:00-06:00"})
        self.at(12 * 60)
        path = self.settled_file(".Another (2026).mkv")
        main.scan_once()
        self.assertIsNotNone(self.queued_for(path), "the watcher stopped queueing outside the window")

    def test_a_normal_library_converts_out_of_the_box(self):
        """The stranger's first boot: ordinary visible files, and it just works.

        This is the default the 1.0 rename bought. Before it, hidden_only's
        predecessor defaulted the other way, so a stranger who pointed the
        container at a normal library got a healthy container that scanned
        forever and converted nothing, with no error anywhere saying why.
        """
        visible = self.settled_file("Movie (2026).mkv")
        main.scan_once()
        self.assertIsNotNone(self.queued_for(visible),
                             "a visible file must be eligible by default")

    def test_a_subtitle_sidecar_is_never_mistaken_for_something_to_convert(self):
        """The worker must not eat what it just wrote.

        Extraction leaves .srt and .ass files in a watched folder, hidden until
        the reveal - and a hidden file is exactly what the watcher is looking
        for. They stay out of the queue because they are not video extensions,
        which is a rule that lives in a setting somebody can edit, so it is
        asserted here rather than assumed.
        """
        store.save_settings(main.db(), {"hidden_only": True})
        hidden = [self.settled_file(n) for n in (".Dark.eng.srt", ".Dark.jpn.ass", ".Dark.eng.forced.srt")]
        visible = [self.settled_file(n) for n in ("Dark.eng.srt", "Dark.jpn.ass")]
        film = self.settled_file(".Dark.mkv")
        main.scan_once()
        for path in hidden + visible:
            self.assertIsNone(self.queued_for(path), f"the watcher queued {os.path.basename(path)}")
        self.assertIsNotNone(self.queued_for(film), "the film beside them stopped being eligible")
        # And the API refuses one by hand, so nobody can queue it past the walk.
        for path in hidden + visible:
            self.assertFalse(core.validate_path(path, [self.media])[0])

    def test_hidden_only_says_why_it_skipped_instead_of_scanning_in_silence(self):
        """The other mode, and the silence it must not fall back into.

        Turning hidden_only on when nothing writes the dot is the one way back
        into "converts nothing and never says why", so the count is what lets
        the page explain an empty queue.
        """
        store.save_settings(main.db(), {"hidden_only": True})
        self.addCleanup(setattr, main, "VISIBLE_ONLY_SKIPPED", main.VISIBLE_ONLY_SKIPPED)
        main.VISIBLE_ONLY_SKIPPED = 0
        visible = self.settled_file("Movie (2026).mkv")
        self.settled_file("poster.jpg")  # not a candidate, so not counted
        main.scan_once()
        self.assertIsNone(self.queued_for(visible), "hidden_only must exclude a visible file")
        self.assertEqual(main.VISIBLE_ONLY_SKIPPED, 1)
        self.assertEqual(main._run_state_view()["visible_only_skipped"], 1)

        # One hidden file means the dot convention IS in use here, so the same
        # visible files are the filter doing its job rather than a dead install.
        self.settled_file(".Another (2026).mkv")
        main.scan_once()
        self.assertEqual(main.VISIBLE_ONLY_SKIPPED, 0)


class Throttle(RunStateCase):
    def test_the_throttle_wraps_the_command_that_gets_recorded(self):
        store.save_settings(main.db(), {"encode_nice": 10, "encode_idle_io": True, "encode_threads": 3})
        job_id = str(uuid.uuid4())
        conn = main.db()
        conn.execute("INSERT INTO jobs (id, path, state, kind, created) VALUES (?,?,?,?,?)",
                     (job_id, "/media/x.mkv", "running", "transcode", time.time()))
        conn.commit()
        with main._jobs_lock:
            main._running[job_id] = {"cancel": False, "proc": None}
        self.addCleanup(main._running.clear)
        names = core.plan_names("/media/Movies/.Movie.mkv")
        seen = []

        class Proc:
            returncode = 0
            stdout = iter(())
            stderr = iter(())

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        def fake_popen(args, **_kwargs):
            seen.append(args)
            return Proc()

        with mock.patch.object(main, "encoding_profile",
                               lambda: {"encoder": "libx265", "quality": 24, "preset": "", "profile": "",
                                        "max_height": 0, "audio_codec": "aac", "audio_bitrate": 192,
                                        "audio_channels": 2}), \
                mock.patch.object(main.subprocess, "Popen", fake_popen):
            ok, _warning, _error = main.run_encode(job_id, names.source, names, core.Probe(60.0, 1, 1, 0), False)
        self.assertTrue(ok)
        self.assertEqual(seen[0][:7], ["ionice", "-t", "-c", "3", "nice", "-n", "10"])
        self.assertEqual(seen[0][7], "ffmpeg")
        self.assertIn("-threads", seen[0])
        # log_tail's whole job is to say what actually ran.
        recorded = conn.execute("SELECT log_tail FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        self.assertEqual(recorded, " ".join(seen[0]))


class Webhook(RunStateCase):
    def job(self, state):
        job_id = str(uuid.uuid4())
        conn = main.db()
        conn.execute("INSERT INTO jobs (id, path, state, kind, created, output) VALUES (?,?,?,?,?,?)",
                     (job_id, "/media/Movies/Film.mkv", state, "transcode", time.time(),
                      "/media/Movies/Film.mp4"))
        conn.commit()
        return job_id

    def fire(self, state, wait=5.0):
        sent, delivered = [], threading.Event()

        def record(url, secret, payload, job_id):
            sent.append((url, secret, payload, job_id))
            delivered.set()

        job_id = self.job(state)
        with mock.patch.object(main, "_post_webhook", record):
            main.webhook_after(job_id)
            delivered.wait(wait)
        return sent

    def test_nothing_is_sent_when_no_url_is_configured(self):
        # A short wait, because webhook_after returns before it starts a thread
        # when there is no URL - waiting the full timeout for a delivery that is
        # never coming put five seconds into a suite that runs in one.
        self.assertEqual(self.fire("done", wait=0.2), [])

    def test_the_payload_is_the_public_job_shape(self):
        store.save_settings(main.db(), {"webhook_url": "https://example.invalid/hook"})
        [(url, _secret, payload, _job_id)] = self.fire("failed")
        self.assertEqual(url, "https://example.invalid/hook")
        self.assertEqual(payload["event"], "job.failed")
        self.assertEqual(payload["version"], main.VERSION)
        self.assertEqual(payload["job"]["output"], "/media/Movies/Film.mp4")
        # log_tail holds the ffmpeg argv and absolute container paths.
        self.assertNotIn("log_tail", payload["job"])

    def test_a_receiver_that_explodes_never_reaches_the_job(self):
        store.save_settings(main.db(), {"webhook_url": "https://example.invalid/hook"})
        job_id = self.job("done")
        with mock.patch.object(main, "cfg", side_effect=RuntimeError("boom")):
            main.webhook_after(job_id)  # must not raise
        self.assertEqual(main.db().execute(
            "SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0], "done")

    def test_the_signature_covers_the_bytes_that_were_sent(self):
        import hashlib
        import hmac
        posted = []

        class FakeOpener:
            def open(self, req, timeout=None):
                posted.append(req)
                return mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: False)

        with mock.patch.object(main.arr_client, "_opener", FakeOpener()), \
                mock.patch.object(main.arr_client, "blocked_reason", lambda url: None):
            main._post_webhook("https://example.invalid/hook", "s3cret", {"event": "job.done"}, "abcdef12")
        [req] = posted
        expected = hmac.new(b"s3cret", req.data, hashlib.sha256).hexdigest()
        self.assertEqual(req.get_header("X-transcodearr-signature"), f"sha256={expected}")

    def test_an_unreachable_receiver_is_a_log_line_and_never_a_failed_job(self):
        # The real failure, not a mocked one: a receiver that has moved, or a
        # container that is down. The media is already correct on disk by the
        # time this runs, so nothing here may undo that or raise into the worker.
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        url = "http://127.0.0.1:%d/hook" % dead_port
        store.save_settings(main.db(), {"webhook_url": url})
        job_id = self.job("done")
        with self.assertLogs(main.log, level="WARNING") as logged:
            main._post_webhook(url, "s3cret", {"event": "job.done"}, job_id)  # must not raise
        self.assertIn("failed", logged.output[0])
        # And the job it was announcing is exactly as it was: this is the call
        # webhook_after hands to a daemon thread, so a refusal here is the whole
        # blast radius of a receiver that has moved.
        self.assertEqual(main.db().execute(
            "SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0], "done")

    def test_a_link_local_receiver_is_refused(self):
        posted = []

        class FakeOpener:
            def open(self, req, timeout=None):
                posted.append(req)

        with mock.patch.object(main.arr_client, "_opener", FakeOpener()):
            main._post_webhook("http://169.254.169.254/latest/meta-data", "", {}, "abcdef12")
        self.assertEqual(posted, [])


class JellyfinRefresh(RunStateCase):
    """The Jellyfin call lives under the webhook's rule: after the media is
    correct on disk, on a thread, and its outcome is a note on the job."""

    def done_job(self, rescan=None):
        job_id = str(uuid.uuid4())
        conn = main.db()
        conn.execute("INSERT INTO jobs (id, path, state, kind, created, output, rescan) VALUES (?,?,?,?,?,?,?)",
                     (job_id, "/media/Movies/Film.mkv", "done", "transcode", time.time(),
                      "/media/Movies/Film.mp4", rescan))
        conn.commit()
        return job_id

    def rescan(self, job_id):
        return main.db().execute("SELECT rescan FROM jobs WHERE id=?", (job_id,)).fetchone()[0]

    def test_the_api_key_is_a_secret(self):
        self.assertIn("jellyfin_api_key", store.SECRET_KEYS)

    def test_nothing_happens_without_a_url(self):
        job_id = self.done_job()
        with mock.patch.object(main, "notify_arrs", lambda path: None), \
                mock.patch.object(main, "_post_jellyfin", side_effect=AssertionError("posted")):
            main.rescan_after(job_id, "/media/Movies/Film.mp4")
        self.assertIsNone(self.rescan(job_id))

    def test_a_file_under_no_mapped_prefix_is_said_not_guessed(self):
        store.save_settings(main.db(), {"jellyfin_url": "http://jellyfin:8096",
                                        "jellyfin_path_map": "/tv=/data/tv"})
        job_id = self.done_job()
        with mock.patch.object(main, "notify_arrs", lambda path: "Radarr: rescanning"), \
                mock.patch.object(main, "_post_jellyfin", side_effect=AssertionError("posted")):
            main.rescan_after(job_id, "/media/Movies/Film.mp4")
        self.assertEqual(self.rescan(job_id),
                         "Radarr: rescanning | jellyfin: no path map for /media/Movies/Film.mp4")

    def test_the_translated_path_goes_out_on_a_thread_after_the_arrs(self):
        store.save_settings(main.db(), {"jellyfin_url": "http://jellyfin:8096/", "jellyfin_api_key": "k3y",
                                        "jellyfin_path_map": "/media=/data"})
        sent, delivered = [], threading.Event()

        def record(url, api_key, path, job_id):
            sent.append((url, api_key, path, job_id))
            delivered.set()

        job_id = self.done_job()
        with mock.patch.object(main, "notify_arrs", lambda path: None), \
                mock.patch.object(main, "_post_jellyfin", record):
            main.rescan_after(job_id, "/media/Movies/Film.mp4")
            delivered.wait(5.0)
        self.assertEqual(sent, [("http://jellyfin:8096", "k3y", "/data/Movies/Film.mp4", job_id)])

    def test_the_request_is_what_jellyfin_documents_and_the_outcome_lands_on_the_job(self):
        import json
        posted = []

        class FakeOpener:
            def open(self, req, timeout=None):
                posted.append((req, timeout))
                return mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: False)

        job_id = self.done_job(rescan="Radarr: rescanning")
        with mock.patch.object(main.arr_client, "_opener", FakeOpener()), \
                mock.patch.object(main.arr_client, "blocked_reason", lambda url: None):
            main._post_jellyfin("http://jellyfin:8096", "k3y", "/data/Movies/Film.mp4", job_id)
        [(req, timeout)] = posted
        self.assertEqual(req.full_url, "http://jellyfin:8096/Library/Media/Updated")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(timeout, main.WEBHOOK_TIMEOUT)
        self.assertEqual(json.loads(req.data),
                         {"Updates": [{"Path": "/data/Movies/Film.mp4", "UpdateType": "Created"}]})
        self.assertEqual(req.get_header("Authorization"), 'MediaBrowser Token="k3y"')
        self.assertEqual(req.get_header("X-emby-token"), "k3y")
        # Appended, not overwritten: the arr's answer is still there.
        self.assertEqual(self.rescan(job_id), "Radarr: rescanning | jellyfin: ok")

    def test_an_unreachable_jellyfin_is_a_note_and_never_a_failed_job(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        job_id = self.done_job()
        with self.assertLogs(main.log, level="WARNING"):
            main._post_jellyfin("http://127.0.0.1:%d" % dead_port, "k3y", "/data/Film.mp4", job_id)  # must not raise
        self.assertTrue(self.rescan(job_id).startswith("jellyfin: "), self.rescan(job_id))
        self.assertNotEqual(self.rescan(job_id), "jellyfin: ok")
        self.assertEqual(main.db().execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0], "done")

    def test_a_link_local_jellyfin_is_refused(self):
        posted = []

        class FakeOpener:
            def open(self, req, timeout=None):
                posted.append(req)

        job_id = self.done_job()
        with mock.patch.object(main.arr_client, "_opener", FakeOpener()):
            main._post_jellyfin("http://169.254.169.254", "k3y", "/data/Film.mp4", job_id)
        self.assertEqual(posted, [])
        self.assertTrue(self.rescan(job_id).startswith("jellyfin: "), self.rescan(job_id))


class AWorkerThatOutlivesItsJob(RunStateCase):
    """The two ways a worker used to be lost for the life of the container.

    Both were seen live on 2026-09-05: one progress UPDATE lost its race, and
    the job it belonged to read "converting" for two and a half days while that
    worker failed to claim anything, once every five seconds, forever.
    """

    def setUp(self):
        super().setUp()
        with main._jobs_lock:
            main._running.clear()
        self.addCleanup(main._running.clear)

    def queue(self, job_id):
        conn = main.db()
        conn.execute("INSERT INTO jobs (id, path, state, kind, created) VALUES (?,?,?,?,?)",
                     (job_id, "/media/Movies/.%s.mkv" % job_id, "queued", "transcode", time.time()))
        conn.commit()
        return job_id

    def pass_with(self, process):
        with mock.patch.object(main, "time", _StopAtSleep()),                 mock.patch.object(main, "process", process):
            with self.assertRaises(LoopStop):
                main.worker_loop()

    def test_a_job_whose_terminal_write_never_landed_is_not_left_running(self):
        # process() that records nothing: the shape of a crash handler whose own
        # finish() write failed on the same connection that had just failed.
        self.queue("orphan")
        self.pass_with(lambda _job: None)
        self.assertEqual(self.state("orphan"), "failed",
                         "a job the worker stopped working on is still claimed to be running")

    def test_a_worker_can_still_claim_after_a_write_left_a_transaction_open(self):
        # Exactly the live failure. A statement that raises still leaves
        # sqlite3's implicit transaction open, and once ANOTHER connection has
        # committed, that stale snapshot can no longer be upgraded to a write -
        # SQLITE_BUSY, returned instantly, so busy_timeout never waits it out.
        self.queue("poisons")

        def leave_it_open(_job):
            main.db().execute("UPDATE jobs SET progress=1 WHERE id=?", ("poisons",))  # no commit

        self.pass_with(leave_it_open)
        self.assertFalse(main.db().in_transaction, "the worker's connection is still mid-transaction")

        # A second connection commits the next job. This is what makes a stale
        # snapshot fatal rather than merely stale: the worker cannot see this
        # row at all while pinned, and cannot write if it tries.
        other = sqlite3.connect(main.DB_PATH, timeout=5)
        other.execute("INSERT INTO jobs (id, path, state, kind, created) VALUES (?,?,?,?,?)",
                      ("after", "/media/Movies/.after.mkv", "queued", "transcode", time.time()))
        other.commit()
        other.close()

        claimed = []
        self.pass_with(claimed.append)
        self.assertEqual([j["id"] for j in claimed], ["after"],
                         "the worker never claimed again after one lost write")

if __name__ == "__main__":
    unittest.main()
