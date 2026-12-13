import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BRIDGE_PATH = ROOT / "skills/local-review/scripts/gh_bridge.py"
AUTHOR_BRIDGE_PATH = ROOT / "skills/address-feedback/scripts/gh_bridge.py"

spec = importlib.util.spec_from_file_location("gh_bridge", BRIDGE_PATH)
gh_bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gh_bridge)


def _http_resp(status_line: str, body: object | None = None, headers: dict[str, str] | None = None) -> str:
    hdrs = [status_line]
    for k, v in (headers or {}).items():
        hdrs.append(f"{k}: {v}")
    raw = "\r\n".join(hdrs) + "\r\n\r\n"
    if body is not None:
        raw += json.dumps(body)
    return raw


def _api_endpoint(cmd: list[str]) -> str:
    if "-i" in cmd:
        idx = cmd.index("-i")
        if idx + 1 < len(cmd):
            return cmd[idx + 1]
    return ""


class GhBridgeTest(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.td)

    def test_both_skills_have_byte_identical_gh_bridge_regular_files(self):
        self.assertFalse(BRIDGE_PATH.is_symlink())
        self.assertFalse(AUTHOR_BRIDGE_PATH.is_symlink())
        self.assertEqual(BRIDGE_PATH.read_bytes(), AUTHOR_BRIDGE_PATH.read_bytes())

    def test_envelope_roundtrip_and_comment_escaping_and_truncation(self):
        payload = {
            "kind": "review",
            "rev": 2,
            "note": "dash -- triple --- end --> marker",
            "verdict": "fix first",
            "turn": "author",
        }
        env = gh_bridge.encode_envelope("review", payload)
        inner = env.split("\n", 2)[1]
        self.assertNotIn("--", inner)
        parsed = gh_bridge.parse_envelope(f"Some prose\n\n{env}\n")
        self.assertEqual(parsed, ("review", payload))

        # Multiple envelopes -> last wins
        second = {"kind": "author", "in_reply_to_rev": 2}
        body = f"{env}\n\n{gh_bridge.encode_envelope('author', second)}"
        self.assertEqual(gh_bridge.parse_envelope(body), ("author", second))

        # Truncation keeps envelope intact under limit
        big_md = "# Review\n\n" + ("word " * 500) + "\n## Coverage\n\n" + ("cov " * 500)
        composed = gh_bridge.compose_comment(big_md, "review", payload, limit=900)
        self.assertLessEqual(len(composed), 900)
        self.assertEqual(gh_bridge.parse_envelope(composed), ("review", payload))
        self.assertIn("truncated to fit GitHub comment limit", composed)

    def test_trigger_comment_detection(self):
        self.assertTrue(gh_bridge.is_trigger_comment("/local-review"))
        self.assertTrue(gh_bridge.is_trigger_comment("Please re-check\n/local-review --quick"))
        self.assertFalse(gh_bridge.is_trigger_comment("We ran /local-review earlier."))
        self.assertFalse(gh_bridge.is_trigger_comment("```bash\n/local-review\n```"))
        self.assertFalse(gh_bridge.is_trigger_comment("<!--\n/local-review\n-->"))

    def test_trust_filtering(self):
        c_author = {"id": 1, "user": {"login": "Alice"}, "author_association": "NONE"}
        c_collab = {"id": 2, "user": {"login": "Bob"}, "author_association": "COLLABORATOR"}
        c_viewer = {"id": 3, "user": {"login": "RevBot"}, "author_association": "NONE"}
        c_rando = {"id": 4, "user": {"login": "Mallory"}, "author_association": "NONE"}

        kw = dict(pr_author="alice", viewer="revbot", allow_users={"Trusted"}, strict_users=False)
        self.assertTrue(gh_bridge.is_trusted_comment(c_author, **kw))
        self.assertTrue(gh_bridge.is_trusted_comment(c_collab, **kw))
        self.assertTrue(gh_bridge.is_trusted_comment(c_viewer, **kw))
        self.assertFalse(gh_bridge.is_trusted_comment(c_rando, **kw))
        self.assertTrue(gh_bridge.is_trusted_comment({"user": {"login": "trusted"}, "author_association": "NONE"}, **kw))

        strict_kw = dict(pr_author="alice", viewer="revbot", allow_users={"Trusted"}, strict_users=True)
        self.assertFalse(gh_bridge.is_trusted_comment(c_author, **strict_kw))
        self.assertTrue(gh_bridge.is_trusted_comment({"user": {"login": "trusted"}, "author_association": "NONE"}, **strict_kw))

    def test_fetch_state_turns_untrusted_skip_and_reopen(self):
        pr_json = {
            "number": 42,
            "html_url": "https://github.com/o/r/pull/42",
            "state": "open",
            "merged": False,
            "user": {"login": "alice"},
            "base": {"ref": "main", "sha": "base00"},
            "head": {"ref": "feat", "sha": "head11"},
        }
        review_ship = gh_bridge.compose_comment("LGTM", "review", {
            "kind": "review", "rev": 1, "verdict": "ship", "turn": "done", "head_sha": "head11", "base_sha": "base00"
        })
        untrusted_author = gh_bridge.compose_comment("fake", "author", {
            "kind": "author", "in_reply_to_rev": 1, "head_sha": "bad"
        })

        comments_seq = [
            # Initial: no review
            [],
            # Review posted ship (done), plus an untrusted spoofed author comment
            [
                {"id": 10, "user": {"login": "revbot"}, "author_association": "COLLABORATOR", "body": review_ship},
                {"id": 11, "user": {"login": "mallory"}, "author_association": "NONE", "body": untrusted_author},
            ],
            # Human posts /local-review -> re-opens turn to reviewer
            [
                {"id": 10, "user": {"login": "revbot"}, "author_association": "COLLABORATOR", "body": review_ship},
                {"id": 12, "user": {"login": "alice"}, "author_association": "NONE", "body": "/local-review"},
            ],
        ]

        def run_fetch(idx):
            def fake_subproc(cmd, **kw):
                ep = _api_endpoint(cmd)
                if ep == "user":
                    return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "revbot"}), "")
                if ep == "repos/o/r/pulls/42":
                    return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_json), "")
                if ep.startswith("repos/o/r/issues/42/comments"):
                    return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", comments_seq[idx]), "")
                raise AssertionError(f"unexpected cmd: {cmd}")

            out_path = self.td / f"state-{idx}.json"
            buf = io.StringIO()
            with mock.patch("subprocess.run", side_effect=fake_subproc):
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    rc = gh_bridge.main(["fetch-state", "--pr", "https://github.com/o/r/pull/42", "--out", str(out_path)])
            self.assertEqual(rc, 0)
            return json.loads(out_path.read_text()), buf.getvalue()

        s0, _ = run_fetch(0)
        self.assertEqual(s0["turn"], "initial")

        s1, log1 = run_fetch(1)
        self.assertEqual(s1["turn"], "done")
        self.assertEqual(s1["untrusted_skipped"], 1)
        self.assertIn("ignoring untrusted local-review comment 11 from mallory", log1)

        s2, _ = run_fetch(2)
        self.assertEqual(s2["turn"], "reviewer")
        self.assertEqual(s2["latest_trigger"]["comment_id"], 12)

    def test_wait_etag_304_pagination_and_events(self):
        pr_open = {
            "number": 9, "html_url": "https://github.com/o/r/pull/9", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "feat", "sha": "h1"},
        }
        pr_pushed = {**pr_open, "head": {"ref": "feat", "sha": "h2"}}
        review_fix = gh_bridge.compose_comment("fix", "review", {
            "kind": "review", "rev": 1, "verdict": "fix first", "turn": "author", "head_sha": "h1", "base_sha": "b0"
        })
        review_ship = gh_bridge.compose_comment("ship", "review", {
            "kind": "review", "rev": 2, "verdict": "ship", "turn": "done", "head_sha": "h2", "base_sha": "b0"
        })

        # 1) Pagination + 304 ETag reuse + wake on review_ready (exit 0)
        calls = []
        poll = {"n": 0}

        def fake_wait_review(cmd, **kw):
            calls.append(cmd)
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/9":
                if "If-None-Match: \"pr-e1\"" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 304 Not Modified"), "gh: HTTP 304")
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_open, {"Etag": '"pr-e1"'}), "")
            if ep == "repos/o/r/issues/9/comments?per_page=100":
                poll["n"] += 1
                if poll["n"] == 1:
                    # Page 1 points to page 2 via Link header
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        _http_resp("HTTP/2.0 200 OK", [{"id": 1, "body": "hi", "user": {"login": "alice"}}],
                                   {"Link": '<https://api.github.com/repos/o/r/issues/9/comments?per_page=100&page=2>; rel="next"',
                                    "Etag": '"p1"'}),
                        "",
                    )
                return subprocess.CompletedProcess(
                    cmd, 0,
                    _http_resp("HTTP/2.0 200 OK", [
                        {"id": 1, "body": "hi", "user": {"login": "alice"}},
                        {"id": 50, "body": review_fix, "user": {"login": "revbot"}, "author_association": "MEMBER"},
                    ], {"Etag": '"p1-new"'}),
                    "",
                )
            if ep == "repos/o/r/issues/9/comments?per_page=100&page=2":
                if "If-None-Match: \"p2\"" in cmd:
                    # Second poll gets 304 on page 2, then third poll returns 200
                    if poll["n"] == 1:
                        poll["n"] = 2
                        return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 304 Not Modified"), "gh: HTTP 304")
                    return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", []), "")
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", [], {"Etag": '"p2"'}), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        wake_out = self.td / "wake.json"
        with mock.patch("subprocess.run", side_effect=fake_wait_review), mock.patch("time.sleep"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = gh_bridge.main([
                    "wait", "--pr", "o/r#9", "--for", "review", "--after-comment", "5",
                    "--interval", "0.01", "--timeout", "10", "--out", str(wake_out),
                ])
        self.assertEqual(rc, 0)
        ev = json.loads(wake_out.read_text())
        self.assertEqual((ev["event"], ev["rev"], ev["comment_id"]), ("review_ready", 1, 50))
        self.assertTrue(any('If-None-Match: "p2"' in " ".join(c) for c in calls))

        # 2) Terminal ship -> exit 3
        def fake_wait_ship(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/9":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_pushed), "")
            return subprocess.CompletedProcess(
                cmd, 0,
                _http_resp("HTTP/2.0 200 OK", [{"id": 60, "body": review_ship, "user": {"login": "revbot"}, "author_association": "OWNER"}]),
                "",
            )

        with mock.patch("subprocess.run", side_effect=fake_wait_ship), mock.patch("time.sleep"):
            with contextlib.redirect_stdout(io.StringIO()):
                rc_ship = gh_bridge.main([
                    "wait", "--pr", "o/r#9", "--for", "review", "--after-comment", "50", "--timeout", "5"
                ])
        self.assertEqual(rc_ship, 3)

        # 3) Timeout -> exit 2
        def fake_timeout(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/9":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_open), "")
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", []), "")

        ticks = iter([0.0, 0.0, 0.1, 1.0])
        with mock.patch("subprocess.run", side_effect=fake_timeout), mock.patch("time.monotonic", side_effect=lambda: next(ticks, 2.0)), mock.patch("time.sleep"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_to = gh_bridge.main(["wait", "--pr", "o/r#9", "--for", "review", "--after-comment", "50", "--timeout", "0.5"])
        self.assertEqual(rc_to, 2)
        self.assertEqual(json.loads(buf.getvalue())["event"], "timeout")

        # 4) --for push settle debounce (multi-SHA reset + timeout) & --for author head-lag sync
        pr_pushed_2 = {**pr_open, "head": {"ref": "feat", "sha": "h2"}}
        pr_pushed_3 = {**pr_open, "head": {"ref": "feat", "sha": "h3"}}
        clock = {"t": 0.0}
        push_poll = {"n": 0}

        def fake_push(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "revbot"}), "")
            push_poll["n"] += 1
            obj = pr_pushed_2 if push_poll["n"] == 1 else pr_pushed_3
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", obj), "")

        def fake_sleep(secs):
            clock["t"] += secs

        with mock.patch("subprocess.run", side_effect=fake_push), mock.patch(
            "time.monotonic", side_effect=lambda: clock["t"]
        ), mock.patch("time.sleep", side_effect=fake_sleep):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_p = gh_bridge.main([
                    "wait", "--pr", "o/r#9", "--for", "push", "--after-sha", "h1", "--settle", "2", "--interval", "1", "--timeout", "10"
                ])
        self.assertEqual(rc_p, 0)
        ev_p = json.loads(buf.getvalue())
        self.assertEqual((ev_p["event"], ev_p["head_sha"]), ("push_ready", "h3"))
        self.assertGreaterEqual(clock["t"], 3.0)

        # Continuous new SHAs keep resetting debounce until timeout -> exit 2
        clock_to = {"t": 0.0}
        push_seq = {"n": 0}

        def fake_push_reset(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "revbot"}), "")
            push_seq["n"] += 1
            return subprocess.CompletedProcess(
                cmd, 0, _http_resp("HTTP/2.0 200 OK", {**pr_open, "head": {"ref": "feat", "sha": f"sha-{push_seq['n']}"}}), ""
            )

        with mock.patch("subprocess.run", side_effect=fake_push_reset), mock.patch(
            "time.monotonic", side_effect=lambda: clock_to["t"]
        ), mock.patch("time.sleep", side_effect=lambda s: clock_to.__setitem__("t", clock_to["t"] + s)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_pto = gh_bridge.main([
                    "wait", "--pr", "o/r#9", "--for", "push", "--after-sha", "h1", "--settle", "2", "--interval", "1", "--timeout", "3.5"
                ])
        self.assertEqual(rc_pto, 2)
        self.assertEqual(json.loads(buf.getvalue())["event"], "timeout")

        # Author comment arrives before PR head ref updates, then PR head catches up
        author_msg = gh_bridge.compose_comment("fixed", "author", {
            "kind": "author", "in_reply_to_rev": 1, "head_sha": "h2", "prev_head_sha": "h1", "responses": []
        })
        pr_calls = {"n": 0}
        def fake_author_lag(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "revbot"}), "")
            if ep == "repos/o/r/pulls/9":
                pr_calls["n"] += 1
                obj = pr_open if pr_calls["n"] == 1 else pr_pushed
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", obj), "")
            return subprocess.CompletedProcess(
                cmd, 0,
                _http_resp("HTTP/2.0 200 OK", [{"id": 77, "body": author_msg, "user": {"login": "alice"}}]),
                "",
            )

        with mock.patch("subprocess.run", side_effect=fake_author_lag), mock.patch("time.sleep"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_a = gh_bridge.main(["wait", "--pr", "o/r#9", "--for", "author", "--after-comment", "50", "--timeout", "10"])
        self.assertEqual(rc_a, 0)
        ev_a = json.loads(buf.getvalue())
        self.assertEqual((ev_a["event"], ev_a["head_sha"]), ("author_ready", "h2"))

    def test_post_review_and_post_author_validation(self):
        rep = self.td / "rep.md"
        rep.write_text("# Report\n\nAll clear\n")
        state = self.td / "state.json"
        state.write_text(json.dumps({
            "kind": "review", "rev": 1, "verdict": "fix first", "turn": "author", "head_sha": "h1", "base_sha": "b0"
        }))
        posted_bodies = []

        def fake_post(cmd, input=None, **kw):
            if cmd[1] == "api" and "-X" in cmd and "POST" in cmd:
                posted_bodies.append(json.loads(input)["body"])
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 999, "html_url": "https://gh/c/999"}), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_post):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = gh_bridge.main(["post-review", "--pr", "o/r#5", "--report", str(rep), "--state-json", str(state)])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["comment_id"], 999)
        self.assertEqual(gh_bridge.parse_envelope(posted_bodies[-1])[0], "review")

        # List-shaped --state-json fails fast before calling gh
        bad_state = self.td / "bad_state.json"
        bad_state.write_text(json.dumps([1, 2]))
        with mock.patch("subprocess.run") as m_run:
            with self.assertRaises(SystemExit) as cm_state:
                gh_bridge.main(["post-review", "--pr", "o/r#5", "--report", str(rep), "--state-json", str(bad_state)])
        self.assertIn("expected a JSON object", str(cm_state.exception))
        m_run.assert_not_called()

        # Missing note/evidence for disagree -> fails cleanly before calling gh
        bad_resp = self.td / "bad.json"
        bad_resp.write_text(json.dumps([{"id": "F1", "action": "disagree"}]))
        with mock.patch("subprocess.run") as m_run:
            with self.assertRaises(SystemExit) as cm_resp:
                gh_bridge.main([
                    "post-author", "--pr", "o/r#5", "--responses-json", str(bad_resp),
                    "--in-reply-to-rev", "1", "--in-reply-to-comment", "999", "--head", "h2",
                ])
        self.assertIn("requires a non-empty note or evidence", str(cm_resp.exception))
        m_run.assert_not_called()

        good_resp = self.td / "good.json"
        good_resp.write_text(json.dumps([
            {"id": "F1", "action": "fixed", "commit": "h2", "evidence": "a.py:1", "note": "fixed | pipe"}
        ]))
        with mock.patch("subprocess.run", side_effect=fake_post):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc2 = gh_bridge.main([
                    "post-author", "--pr", "o/r#5", "--responses-json", str(good_resp),
                    "--in-reply-to-rev", "1", "--in-reply-to-comment", "999", "--head", "h2", "--prev-head", "h1",
                ])
        self.assertEqual(rc2, 0)
        self.assertIn("fixed \\| pipe", posted_bodies[-1])
        self.assertEqual(gh_bridge.parse_envelope(posted_bodies[-1])[0], "author")

    def test_sync_head_dirty_refusal_and_clean_checkout_with_shallow_fallback(self):
        pr_json = {
            "number": 3, "html_url": "https://github.com/o/r/pull/3", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "prbase"}, "head": {"ref": "feat", "sha": "prhead"},
        }

        def fake_dirty(cmd, **kw):
            if cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_json), "")
            if cmd[:4] == ["git", "-C", str(self.td), "status"]:
                return subprocess.CompletedProcess(cmd, 0, " M modified.py\n", "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_dirty):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = gh_bridge.main(["sync-head", "--pr", "o/r#3", "--repo-dir", str(self.td), "--allow-checkout"])
        self.assertEqual(rc, 1)
        self.assertIn("uncommitted changes", err.getvalue())

        git_calls = []
        clean_pr = {**pr_json, "head": {"ref": "feat", "sha": "deadbeef"}}

        def fake_clean(cmd, **kw):
            if cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", clean_pr), "")
            git_calls.append(cmd[3:])
            sub = cmd[3]
            if sub == "status":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if sub == "fetch":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if sub == "rev-parse":
                return subprocess.CompletedProcess(cmd, 0, "deadbeef\n" if "pr-3-head" in cmd[4] else "basetip\n", "")
            if sub == "merge-base":
                return subprocess.CompletedProcess(cmd, 1, "", "fatal: Not a valid commit")  # shallow clone
            if sub == "checkout":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise AssertionError(f"unexpected git cmd: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_clean):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = gh_bridge.main(["sync-head", "--pr", "o/r#3", "--repo-dir", str(self.td), "--allow-checkout"])
        self.assertEqual(rc, 0)
        res = json.loads(out.getvalue())
        self.assertEqual((res["head_sha"], res["merge_base"], res["checked_out"]), ("deadbeef", "prbase", True))
        self.assertIn("falling back to PR base_sha", err.getvalue())
        self.assertIn(["checkout", "--detach", "deadbeef"], git_calls)

        # Persistent SHA mismatch between API head and fetched remote -> fails cleanly
        with mock.patch("subprocess.run", side_effect=lambda cmd, **kw: (
            subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_json), "")
            if cmd[0] == "gh"
            else fake_clean(cmd, **kw)
        )):
            err_mm = io.StringIO()
            with contextlib.redirect_stderr(err_mm):
                rc_mm = gh_bridge.main(["sync-head", "--pr", "o/r#3", "--repo-dir", str(self.td)])
        self.assertEqual(rc_mm, 1)
        self.assertIn("!= expected API head", err_mm.getvalue())

        # Race retry: first API call has stale sha, refresh returns deadbeef -> succeeds
        gh_poll = {"n": 0}

        def fake_race(cmd, **kw):
            if cmd[0] == "gh":
                gh_poll["n"] += 1
                obj = pr_json if gh_poll["n"] == 1 else clean_pr
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", obj), "")
            return fake_clean(cmd, **kw)

        with mock.patch("subprocess.run", side_effect=fake_race):
            out_r = io.StringIO()
            with contextlib.redirect_stdout(out_r), contextlib.redirect_stderr(io.StringIO()):
                rc_r = gh_bridge.main(["sync-head", "--pr", "o/r#3", "--repo-dir", str(self.td)])
        self.assertEqual(rc_r, 0)
        self.assertEqual(json.loads(out_r.getvalue())["pr_head_sha"], "deadbeef")

    def test_wait_zero_comments_uses_etag_without_uncached_refetch(self):
        pr_open = {
            "number": 11, "html_url": "https://github.com/o/r/pull/11", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "feat", "sha": "h1"},
        }
        comment_calls = []

        def fake_subproc(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/11":
                if 'If-None-Match: "pr-e0"' in cmd:
                    return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 304 Not Modified"), "gh: HTTP 304")
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_open, {"Etag": '"pr-e0"'}), "")
            if ep.startswith("repos/o/r/issues/11/comments"):
                comment_calls.append(cmd)
                if 'If-None-Match: "c-empty"' in cmd:
                    return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 304 Not Modified"), "gh: HTTP 304")
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", [], {"Etag": '"c-empty"'}), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        ticks = iter([0.0, 0.0, 0.1, 0.2, 0.6])
        with mock.patch("subprocess.run", side_effect=fake_subproc), mock.patch(
            "time.monotonic", side_effect=lambda: next(ticks, 2.0)
        ), mock.patch("time.sleep"):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = gh_bridge.main([
                    "wait", "--pr", "o/r#11", "--for", "review", "--after-comment", "0", "--interval", "0.1", "--timeout", "0.5"
                ])
        self.assertEqual(rc, 2)
        self.assertEqual(len(comment_calls), 2)
        self.assertFalse(any("If-None-Match" in x for x in comment_calls[0]))
        self.assertIn('If-None-Match: "c-empty"', comment_calls[1])

    def test_resolve_pr_target_omitted_and_hash_prefix(self):
        def fake_gh(cmd, **kw):
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"number": 77, "url": "https://github.com/o/r/pull/77"}), ""
                )
            if cmd[:3] == ["gh", "repo", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"nameWithOwner": "o/r"}), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_gh):
            self.assertEqual(gh_bridge.resolve_pr_target(None, None), ("github.com", "o/r", 77))
            self.assertEqual(gh_bridge.resolve_pr_target("#42", "other/repo"), ("github.com", "other/repo", 42))
            self.assertEqual(gh_bridge.resolve_pr_target("#42", None), ("github.com", "o/r", 42))
            self.assertEqual(
                gh_bridge.resolve_pr_target("https://ghe.example.com/org/repo/pull/9", None),
                ("ghe.example.com", "org/repo", 9),
            )
            self.assertEqual(
                gh_bridge.resolve_pr_target("#42", "org/repo", hostname="ghe.example.com"),
                ("ghe.example.com", "org/repo", 42),
            )

        with self.assertRaises(gh_bridge.GhError):
            gh_bridge.resolve_pr_target("#nope", "o/r")
        with self.assertRaises(gh_bridge.GhError) as cm_host:
            gh_bridge.resolve_pr_target("https://ghe.example.com/org/repo/pull/9", None, hostname="github.com")
        self.assertIn("conflicts with --hostname", str(cm_host.exception))

        # GHE hostname forwarding in gh_api_get + cross-host pagination rejection in _next_link
        seen_cmds = []
        with mock.patch("subprocess.run", side_effect=lambda cmd, **kw: (
            seen_cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"id": 9}), "")
        )):
            gh_bridge.gh_api_get("repos/org/repo/pulls/9", hostname="ghe.example.com")
        self.assertEqual(seen_cmds[0][:5], ["gh", "api", "--hostname", "ghe.example.com", "-i"])

        with self.assertRaises(gh_bridge.GhError) as cm_link:
            gh_bridge._next_link(
                {"link": '<https://evil.example.com/repos/o/r/issues/1/comments?page=2>; rel="next"'},
                expected_host="github.com",
            )
        self.assertIn("does not match expected host", str(cm_link.exception))

    def test_pr_etag_string_reuse_across_304s_and_corrupt_wait_state(self):
        pr_open = {
            "number": 14, "html_url": "https://github.com/o/r/pull/14", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "feat", "sha": "h1"},
        }
        state_file = self.td / "wait_state.json"
        state_file.write_text(json.dumps({"after_comment": 0, "etag_pr": {"bad": "dict"}}))
        pr_calls = []

        def fake_subproc(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/14":
                pr_calls.append(cmd)
                if 'If-None-Match: "pr-1"' in cmd:
                    return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 304 Not Modified"), "gh: HTTP 304")
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_open, {"Etag": '"pr-1"'}), "")
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", []), "")

        clock = {"t": 0.0}
        with mock.patch("subprocess.run", side_effect=fake_subproc), mock.patch(
            "time.monotonic", side_effect=lambda: clock["t"]
        ), mock.patch("time.sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = gh_bridge.main([
                    "wait", "--pr", "o/r#14", "--for", "review", "--state-file", str(state_file),
                    "--interval", "0.2", "--timeout", "0.5",
                ])
        self.assertEqual(rc, 2)
        self.assertGreaterEqual(len(pr_calls), 3)
        self.assertFalse(any("If-None-Match" in x for x in pr_calls[0]))
        self.assertIn('If-None-Match: "pr-1"', pr_calls[1])
        self.assertIn('If-None-Match: "pr-1"', pr_calls[2])
        saved = json.loads(state_file.read_text())
        self.assertEqual(saved["etag_pr"], '"pr-1"')

    def test_linear_comment_scanning_and_untrusted_prefilter(self):
        untrusted_big = "<!-- local-review:review:v1 " + ("-" * 200000)
        comments = [{"id": 1, "user": {"login": "mallory"}, "author_association": "NONE", "body": untrusted_big}]
        with mock.patch.object(gh_bridge, "parse_envelope", wraps=gh_bridge.parse_envelope) as spy:
            with contextlib.redirect_stderr(io.StringIO()):
                res = gh_bridge.analyze_comments(
                    comments, pr_author="alice", viewer="revbot", allow_users=set(), strict_users=False
                )
        spy.assert_not_called()
        self.assertEqual(res["untrusted_skipped"], 1)
        self.assertIsNone(res["latest_review"])

        # Direct linear scan on huge unterminated marker from trusted user finishes cleanly
        self.assertIsNone(gh_bridge.parse_envelope(untrusted_big))
        self.assertEqual(gh_bridge._strip_html_comments("ok <!-- " + ("-" * 200000)), "ok ")
        trusted_comments = [{"id": 2, "user": {"login": "revbot"}, "author_association": "OWNER", "body": untrusted_big}]
        res2 = gh_bridge.analyze_comments(
            trusted_comments, pr_author="alice", viewer="revbot", allow_users=set(), strict_users=False
        )
        self.assertIsNone(res2["latest_review"])

    def test_role_review_rejects_external_pr_author_spoof(self):
        spoof_review = gh_bridge.compose_comment("fake ship", "review", {
            "kind": "review", "rev": 1, "verdict": "ship", "turn": "done", "head_sha": "h1", "base_sha": "b0"
        })
        author_reply = gh_bridge.compose_comment("reply", "author", {
            "kind": "author", "in_reply_to_rev": 1, "in_reply_to_comment_id": 5, "head_sha": "h2", "responses": []
        })
        comments = [
            {"id": 10, "user": {"login": "contrib"}, "author_association": "NONE", "body": spoof_review},
            {"id": 11, "user": {"login": "contrib"}, "author_association": "NONE", "body": author_reply},
            {"id": 12, "user": {"login": "contrib"}, "author_association": "NONE", "body": "/local-review"},
        ]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            res = gh_bridge.analyze_comments(
                comments, pr_author="contrib", viewer="revbot", allow_users=set(), strict_users=False
            )
        self.assertIsNone(res["latest_review"])
        self.assertEqual(res["untrusted_skipped"], 1)
        self.assertIn("unauthorized review verdict comment 10 from contrib", err.getvalue())
        self.assertEqual(res["latest_author"]["comment_id"], 11)
        self.assertEqual(res["latest_trigger"]["comment_id"], 12)

    def test_author_matches_review_and_stale_reply_cases(self):
        def mk_rev(cid, rev):
            body = gh_bridge.compose_comment(f"r{rev}", "review", {
                "kind": "review", "rev": rev, "verdict": "fix first", "turn": "author", "head_sha": f"h{rev}", "base_sha": "b0"
            })
            return {"id": cid, "user": {"login": "revbot"}, "author_association": "OWNER", "body": body}

        def mk_auth(cid, r_rev, r_cid):
            body = gh_bridge.compose_comment("done", "author", {
                "kind": "author", "in_reply_to_rev": r_rev, "in_reply_to_comment_id": r_cid, "head_sha": "hx", "responses": []
            })
            return {"id": cid, "user": {"login": "alice"}, "author_association": "NONE", "body": body}

        # Case A: Normal Rev 1 -> Author reply -> Rev 2 resets latest_author without flagging stale
        res_a = gh_bridge.analyze_comments(
            [mk_rev(10, 1), mk_auth(11, 1, 10), mk_rev(20, 2)],
            pr_author="alice", viewer="revbot", allow_users=set(), strict_users=False,
        )
        self.assertEqual(res_a["latest_review"]["comment_id"], 20)
        self.assertIsNone(res_a["latest_author"])
        self.assertFalse(res_a["stale_author_skipped"])

        # Case B: Late Rev 1 reply after Rev 2 is skipped; /local-review trigger still yields reviewer turn
        trig = {"id": 22, "user": {"login": "alice"}, "author_association": "NONE", "body": "/local-review"}
        res_b = gh_bridge.analyze_comments(
            [mk_rev(10, 1), mk_rev(20, 2), mk_auth(21, 1, 10), trig],
            pr_author="alice", viewer="revbot", allow_users=set(), strict_users=False,
        )
        self.assertIsNone(res_b["latest_author"])
        self.assertTrue(res_b["stale_author_skipped"])
        self.assertEqual(
            gh_bridge.compute_turn("OPEN", res_b["latest_review"], res_b["latest_author"], res_b["latest_trigger"], "h2"),
            "reviewer",
        )

        # Case C: Valid Rev 2 reply followed by a late Rev 1 reply keeps valid Rev 2 reply intact
        res_c = gh_bridge.analyze_comments(
            [mk_rev(10, 1), mk_rev(20, 2), mk_auth(21, 2, 20), mk_auth(22, 1, 10)],
            pr_author="alice", viewer="revbot", allow_users=set(), strict_users=False,
        )
        self.assertEqual(res_c["latest_author"]["comment_id"], 21)
        self.assertTrue(res_c["stale_author_skipped"])

    def test_unreviewed_push_invalidates_ship_in_fetch_state_and_wait(self):
        pr_moved = {
            "number": 31, "html_url": "https://github.com/o/r/pull/31", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "feat", "sha": "h2"},
        }
        ship_rev = gh_bridge.compose_comment("LGTM", "review", {
            "kind": "review", "rev": 1, "verdict": "ship", "turn": "done", "head_sha": "h1", "base_sha": "b0"
        })
        comments = [{"id": 50, "user": {"login": "revbot"}, "author_association": "OWNER", "body": ship_rev}]

        def fake_gh(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/31":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_moved), "")
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", comments), "")

        out_fs = self.td / "fs.json"
        with mock.patch("subprocess.run", side_effect=fake_gh):
            with contextlib.redirect_stdout(io.StringIO()):
                rc_fs = gh_bridge.main(["fetch-state", "--pr", "o/r#31", "--out", str(out_fs)])
        self.assertEqual(rc_fs, 0)
        self.assertEqual(json.loads(out_fs.read_text())["turn"], "reviewer")

        # wait --for review must NOT exit 3 (terminal) when PR moved past shipped sha
        clock = {"t": 0.0}
        with mock.patch("subprocess.run", side_effect=fake_gh), mock.patch(
            "time.monotonic", side_effect=lambda: clock["t"]
        ), mock.patch("time.sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)):
            with contextlib.redirect_stdout(io.StringIO()):
                rc_w = gh_bridge.main([
                    "wait", "--pr", "o/r#31", "--for", "review", "--after-comment", "0", "--interval", "0.2", "--timeout", "0.5"
                ])
        self.assertEqual(rc_w, 2)

    def test_pr_closed_during_author_head_lag_returns_exit_3(self):
        pr_open = {
            "number": 41, "html_url": "https://github.com/o/r/pull/41", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "feat", "sha": "h1"},
        }
        pr_merged = {**pr_open, "state": "closed", "merged": True}
        author_msg = gh_bridge.compose_comment("fixed", "author", {
            "kind": "author", "in_reply_to_rev": 1, "head_sha": "h2", "prev_head_sha": "h1", "responses": []
        })
        pr_n = {"n": 0}

        def fake_subproc(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "revbot"}), "")
            if ep == "repos/o/r/pulls/41":
                pr_n["n"] += 1
                obj = pr_open if pr_n["n"] == 1 else pr_merged
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", obj), "")
            return subprocess.CompletedProcess(
                cmd, 0, _http_resp("HTTP/2.0 200 OK", [{"id": 88, "body": author_msg, "user": {"login": "alice"}}]), ""
            )

        with mock.patch("subprocess.run", side_effect=fake_subproc), mock.patch("time.sleep"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = gh_bridge.main(["wait", "--pr", "o/r#41", "--for", "author", "--after-comment", "10", "--timeout", "5"])
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out.getvalue())["event"], "pr_closed")

    def test_post_comment_idempotent_reconciliation(self):
        env_body = gh_bridge.compose_comment("body", "review", {"kind": "review", "rev": 1, "op_id": "op123"})

        # a) Transient POST failure where comment actually landed -> returns existing without second POST
        with mock.patch.object(gh_bridge, "gh_api_post", side_effect=gh_bridge.GhError("timed out", transient=True)) as m_post, mock.patch.object(
            gh_bridge, "fetch_comments", return_value=(True, "u", "e", [{"id": 501, "body": env_body}])
        ):
            res = gh_bridge.post_comment_idempotent("o/r", 1, env_body, "op123")
        self.assertEqual(res["id"], 501)
        self.assertEqual(m_post.call_count, 1)

        # b) Transient POST failure where comment absent -> retries POST once and succeeds
        with mock.patch.object(
            gh_bridge, "gh_api_post", side_effect=[gh_bridge.GhError("timed out", transient=True), {"id": 502}]
        ) as m_post2, mock.patch.object(
            gh_bridge, "fetch_comments", return_value=(True, "u", "e", [])
        ):
            res2 = gh_bridge.post_comment_idempotent("o/r", 1, env_body, "op123")
        self.assertEqual(res2["id"], 502)
        self.assertEqual(m_post2.call_count, 2)

        # c) Transient POST failure + failed reconciliation -> raises GhError without second POST
        with mock.patch.object(
            gh_bridge, "gh_api_post", side_effect=gh_bridge.GhError("timed out", transient=True)
        ) as m_post3, mock.patch.object(
            gh_bridge, "fetch_comments", side_effect=gh_bridge.GhError("api down", transient=True)
        ):
            with self.assertRaises(gh_bridge.GhError) as cm_rec:
                gh_bridge.post_comment_idempotent("o/r", 1, env_body, "op123")
        self.assertIn("reconciliation failed", str(cm_rec.exception))
        self.assertEqual(m_post3.call_count, 1)

    def test_explicit_github_com_overrides_conflicting_gh_host(self):
        pr_json = {
            "number": 33, "html_url": "https://github.com/org/repo/pull/33", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "feat", "sha": "h1"},
        }
        seen_cmds: list[list[str]] = []
        seen_envs: list[dict[str, str] | None] = []

        def fake_subproc(cmd, env=None, input=None, **kw):
            seen_cmds.append(cmd)
            seen_envs.append(env)
            if cmd[:3] == ["gh", "repo", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"nameWithOwner": "org/repo"}), "")
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"number": 33, "url": "https://github.com/org/repo/pull/33"}), ""
                )
            if "-X" in cmd and "POST" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 777, "html_url": "https://github.com/org/repo/pull/33#issuecomment-777"}), "")
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "revbot"}), "")
            if ep == "repos/org/repo/pulls/33":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_json), "")
            if ep.startswith("repos/org/repo/issues/33/comments"):
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", []), "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        rep = self.td / "rep.md"
        rep.write_text("# Report\n\nOk\n")
        state = self.td / "state.json"
        state.write_text(json.dumps({
            "kind": "review", "rev": 1, "verdict": "fix first", "turn": "author", "head_sha": "h1", "base_sha": "b0"
        }))

        with mock.patch.dict(os.environ, {"GH_HOST": "enterprise.example"}):
            with mock.patch("subprocess.run", side_effect=fake_subproc):
                out_res = io.StringIO()
                with contextlib.redirect_stdout(out_res):
                    rc_r = gh_bridge.main(["resolve-pr", "--pr", "https://github.com/org/repo/pull/33"])
                self.assertEqual(rc_r, 0)
                resolved = json.loads(out_res.getvalue())
                self.assertEqual(resolved["host"], "github.com")

                out_fs = self.td / "fs.json"
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_f = gh_bridge.main(["fetch-state", "--pr", "org/repo#33", "--hostname", "github.com", "--out", str(out_fs)])
                self.assertEqual(rc_f, 0)

                with contextlib.redirect_stdout(io.StringIO()):
                    rc_p = gh_bridge.main([
                        "post-review", "--pr", "org/repo#33", "--hostname", "github.com",
                        "--report", str(rep), "--state-json", str(state),
                    ])
                self.assertEqual(rc_p, 0)

                # All gh api calls must explicitly include --hostname github.com (never enterprise.example)
                api_cmds = [c for c in seen_cmds if c[:2] == ["gh", "api"]]
                self.assertGreaterEqual(len(api_cmds), 5)
                for c in api_cmds:
                    self.assertEqual(c[2:4], ["--hostname", "github.com"])
                    self.assertNotIn("enterprise.example", c)

                # resolve_pr_target forwards GH_HOST=github.com to gh repo view and gh pr view
                seen_cmds.clear()
                seen_envs.clear()
                self.assertEqual(gh_bridge.resolve_pr_target("#33", None, hostname="github.com"), ("github.com", "org/repo", 33))
                self.assertEqual(seen_cmds[-1][:3], ["gh", "repo", "view"])
                self.assertEqual(seen_envs[-1]["GH_HOST"], "github.com")

                self.assertEqual(gh_bridge.resolve_pr_target(None, None, hostname="github.com"), ("github.com", "org/repo", 33))
                self.assertEqual(seen_cmds[-1][:3], ["gh", "pr", "view"])
                self.assertEqual(seen_envs[-1]["GH_HOST"], "github.com")


if __name__ == "__main__":
    unittest.main()
