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
                if 'If-None-Match: "p1"' in cmd and poll["n"] == 1:
                    return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 304 Not Modified"), "gh: HTTP 304")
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
        self.assertTrue(any('If-None-Match: "p1"' in " ".join(c) for c in calls))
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
                return subprocess.CompletedProcess(cmd, 0, "deadbeef\n" if "-head-" in cmd[4] else "basetip\n", "")
            if sub == "merge-base":
                return subprocess.CompletedProcess(cmd, 1, "", "fatal: Not a valid commit")  # shallow clone
            if sub == "checkout":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if sub == "update-ref":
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
        deleted_refs = [c[2] for c in git_calls if c[:2] == ["update-ref", "-d"]]
        self.assertTrue(any(r.startswith("refs/local-review/tmp-3-head-") for r in deleted_refs))
        self.assertTrue(any(r.startswith("refs/local-review/tmp-3-base-") for r in deleted_refs))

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

    def test_wait_for_any_trigger_ready_and_resumed_comment_etag_304(self):
        pr_open = {
            "number": 15, "html_url": "https://github.com/o/r/pull/15", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "feat", "sha": "h1"},
        }
        rev1_body = gh_bridge.compose_comment("fix it", "review", {
            "kind": "review", "rev": 1, "verdict": "fix first", "turn": "author", "head_sha": "h1", "base_sha": "b0",
        })
        old_trig = {"id": 10, "user": {"login": "alice"}, "author_association": "NONE", "body": "/local-review"}
        rev1 = {"id": 20, "user": {"login": "revbot"}, "author_association": "OWNER", "body": rev1_body}
        new_trig = {"id": 30, "user": {"login": "alice"}, "author_association": "NONE", "body": "/local-review"}

        # Case 1: Old trigger before rev1 is cleared by analyze_comments, so wait --for author does NOT wake on it
        def fake_old_trig(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/15":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_open), "")
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", [old_trig, rev1]), "")

        clock1 = {"t": 0.0}
        with mock.patch("subprocess.run", side_effect=fake_old_trig), mock.patch(
            "time.monotonic", side_effect=lambda: clock1["t"]
        ), mock.patch("time.sleep", side_effect=lambda s: clock1.__setitem__("t", clock1["t"] + s)):
            out1 = io.StringIO()
            with contextlib.redirect_stdout(out1):
                rc_to = gh_bridge.main([
                    "wait", "--pr", "o/r#15", "--for", "author", "--after-comment", "5", "--interval", "0.2", "--timeout", "0.3"
                ])
        self.assertEqual(rc_to, 2)

        # Case 2: New trigger after rev1 wakes wait --for any with trigger_ready
        def fake_new_trig(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/15":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_open), "")
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", [old_trig, rev1, new_trig]), "")

        with mock.patch("subprocess.run", side_effect=fake_new_trig):
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc_any = gh_bridge.main(["wait", "--pr", "o/r#15", "--for", "any", "--after-comment", "20", "--timeout", "1"])
        self.assertEqual(rc_any, 0)
        ev_any = json.loads(out2.getvalue())
        self.assertEqual((ev_any["event"], ev_any["comment_id"]), ("trigger_ready", 30))

        # Case 3: Resumed --state-file with comment ETag but cached_comments=None clears ETag on 304 and refetches 200
        state_file = self.td / "resume_wait.json"
        clock2 = {"t": 0.0}
        saw_304 = {"done": False}
        comment_calls: list[list[str]] = []

        def fake_seed_state(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/15":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_open), "")
            return subprocess.CompletedProcess(
                cmd, 0, _http_resp("HTTP/2.0 200 OK", [{"id": 5, "user": {"login": "alice"}, "body": "init"}], {"Etag": '"c-1"'}), ""
            )

        with mock.patch("subprocess.run", side_effect=fake_seed_state), mock.patch(
            "time.monotonic", side_effect=lambda: clock2["t"]
        ), mock.patch("time.sleep", side_effect=lambda s: clock2.__setitem__("t", clock2["t"] + s)):
            with contextlib.redirect_stdout(io.StringIO()):
                rc_seed = gh_bridge.main([
                    "wait", "--pr", "o/r#15", "--for", "review", "--after-comment", "5",
                    "--state-file", str(state_file), "--interval", "0.2", "--timeout", "0.3",
                ])
        self.assertEqual(rc_seed, 2)

        def fake_resume(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            if ep == "repos/o/r/pulls/15":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_open), "")
            comment_calls.append(cmd)
            if any("If-None-Match" in x for x in cmd):
                saw_304["done"] = True
                return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 304 Not Modified"), "gh: HTTP 304")
            return subprocess.CompletedProcess(
                cmd, 0, _http_resp("HTTP/2.0 200 OK", [rev1], {"Etag": '"c-2"'}), ""
            )

        clock3 = {"t": 0.0}
        with mock.patch("subprocess.run", side_effect=fake_resume), mock.patch(
            "time.monotonic", side_effect=lambda: clock3["t"]
        ), mock.patch("time.sleep", side_effect=lambda s: clock3.__setitem__("t", clock3["t"] + s)):
            out3 = io.StringIO()
            with contextlib.redirect_stdout(out3):
                rc_res = gh_bridge.main([
                    "wait", "--pr", "o/r#15", "--for", "review",
                    "--state-file", str(state_file), "--interval", "0.2", "--timeout", "2",
                ])
        self.assertEqual(rc_res, 0)
        self.assertTrue(saw_304["done"])
        self.assertGreaterEqual(len(comment_calls), 2)
        self.assertFalse(any("If-None-Match" in x for x in comment_calls[-1]))
        self.assertEqual(json.loads(out3.getvalue())["comment_id"], 20)

    def test_api_retries_redirects_and_wait_error_abort(self):
        # Resolve PR unrecognized syntax includes supported formats hint
        with self.assertRaises(gh_bridge.GhError) as cm_pr:
            gh_bridge.resolve_pr_target("bad pr syntax!", "o/r")
        self.assertIn("expected number, #number, OWNER/REPO#number, or PR URL", str(cm_pr.exception))

        # gh_api_get retries transient 500 and handles chained redirect headers (302 -> 200)
        attempts = {"n": 0}

        def fake_api(cmd, **kw):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 500 Internal Server Error"), "HTTP 500")
            raw_redirect = (
                "HTTP/2.0 302 Found\r\nLocation: https://api.github.com/repos/o/r/pulls/99\r\n\r\n"
                + _http_resp("HTTP/2.0 200 OK", {"number": 99}, {"Etag": '"r99"'})
            )
            return subprocess.CompletedProcess(cmd, 0, raw_redirect, "")

        with mock.patch("subprocess.run", side_effect=fake_api), mock.patch("time.sleep"):
            code, hdrs, data = gh_bridge.gh_api_get("repos/o/r/pulls/1", retries=3)
        self.assertEqual((code, hdrs.get("etag"), data["number"], attempts["n"]), (200, '"r99"', 99, 2))

        # cmd_wait aborts cleanly when API failures persist past consecutive error budget
        def fake_always_fail(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "alice"}), "")
            return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 500 Internal Server Error"), "HTTP 500")

        clock = {"t": 0.0}
        with mock.patch("subprocess.run", side_effect=fake_always_fail), mock.patch(
            "time.monotonic", side_effect=lambda: clock["t"]
        ), mock.patch("time.sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)):
            out_err, err_io = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_err), contextlib.redirect_stderr(err_io):
                rc_err = gh_bridge.main(["wait", "--pr", "o/r#1", "--for", "review", "--interval", "0.1", "--timeout", "10"])
        self.assertEqual(rc_err, 1)
        self.assertEqual(out_err.getvalue(), "")
        self.assertIn("repeated transient GitHub API errors", err_io.getvalue())

    def test_sync_head_merge_base_success_and_post_validation_errors(self):
        pr_ok = {
            "number": 7, "html_url": "https://github.com/o/r/pull/7", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "prbase"}, "head": {"ref": "feat", "sha": "head777"},
        }
        git_cmds: list[list[str]] = []

        def fake_mb_ok(cmd, **kw):
            if cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_ok), "")
            git_cmds.append(cmd[3:])
            sub = cmd[3]
            if sub in ("fetch", "update-ref"):
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if sub == "rev-parse":
                return subprocess.CompletedProcess(cmd, 0, "head777\n" if "-head-" in cmd[4] else "basetip\n", "")
            if sub == "merge-base":
                return subprocess.CompletedProcess(cmd, 0, "actualbase\n", "")
            raise AssertionError(f"unexpected git cmd: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_mb_ok):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = gh_bridge.main(["sync-head", "--pr", "o/r#7", "--repo-dir", str(self.td)])
        self.assertEqual(rc, 0)
        res = json.loads(out.getvalue())
        self.assertEqual((res["head_sha"], res["merge_base"]), ("head777", "actualbase"))
        self.assertTrue(any(c[0] == "fetch" and "--" in c for c in git_cmds))
        self.assertEqual(len([c for c in git_cmds if c[:2] == ["update-ref", "-d"]]), 2)

        # Unsafe PR base_ref fails cleanly before running git fetch
        for bad_ref in ("", "-flag", "has space"):
            bad_pr = {**pr_ok, "base": {"ref": bad_ref, "sha": "prbase"}}
            with mock.patch("subprocess.run", side_effect=lambda cmd, **kw: (
                subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", bad_pr), "")
                if cmd[0] == "gh"
                else AssertionError(f"git must not run for bad base_ref {bad_ref!r}: {cmd}")
            )):
                err_bad = io.StringIO()
                with contextlib.redirect_stderr(err_bad):
                    rc_bad = gh_bridge.main(["sync-head", "--pr", "o/r#7", "--repo-dir", str(self.td)])
                self.assertEqual(rc_bad, 1)
                self.assertIn("invalid PR base_ref", err_bad.getvalue())

        # Post-review and post-author schema validation errors fail before invoking gh
        rep = self.td / "r.md"
        rep.write_text("# Report\n")
        for bad_state in (
            {"kind": "author", "rev": 1, "verdict": "ship", "turn": "done", "head_sha": "h1", "base_sha": "b0"},
            {"kind": "review", "rev": 1, "verdict": "ship", "turn": "done", "base_sha": "b0"},
            {"kind": "review", "rev": 1, "verdict": "ship", "head_sha": "h1", "base_sha": "b0"},
        ):
            st_p = self.td / "st.json"
            st_p.write_text(json.dumps(bad_state))
            with mock.patch("subprocess.run") as m_gh:
                with self.assertRaises(SystemExit):
                    gh_bridge.main(["post-review", "--pr", "o/r#7", "--report", str(rep), "--state-json", str(st_p)])
            m_gh.assert_not_called()

        for bad_resp in (
            {"not": "a-list"},
            [{"id": "F1", "action": "bogus"}],
            [{"action": "fixed", "commit": "h2"}],
        ):
            rp_p = self.td / "resp.json"
            rp_p.write_text(json.dumps(bad_resp))
            with mock.patch("subprocess.run") as m_gh:
                with self.assertRaises(SystemExit):
                    gh_bridge.main([
                        "post-author", "--pr", "o/r#7", "--responses-json", str(rp_p),
                        "--in-reply-to-rev", "1", "--in-reply-to-comment", "10", "--head", "h2",
                    ])
            m_gh.assert_not_called()

    def test_multipage_etag_detects_page1_edit_and_unclosed_html_comment(self):
        # 1) Multi-page ETag checks page 1 first and catches an edit to an earlier comment on page 1
        p1_ep = "repos/o/r/issues/9/comments?per_page=100"
        p2_ep = "repos/o/r/issues/9/comments?per_page=100&page=2"
        phase = {"edited": False}

        def fake_pages(cmd, **kw):
            ep = _api_endpoint(cmd)
            if ep == p1_ep:
                body = [{"id": 1, "body": "edited" if phase["edited"] else "orig"}]
                if not phase["edited"] and 'If-None-Match: "e1"' in cmd:
                    return subprocess.CompletedProcess(cmd, 1, _http_resp("HTTP/2.0 304 Not Modified"), "HTTP 304")
                return subprocess.CompletedProcess(
                    cmd, 0,
                    _http_resp("HTTP/2.0 200 OK", body, {"Link": f'<https://api.github.com/{p2_ep}>; rel="next"', "Etag": '"e1-new"' if phase["edited"] else '"e1"'}),
                    "",
                )
            if ep == p2_ep:
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", [{"id": 2, "body": "p2"}], {"Etag": '"e2"'}), "")
            raise AssertionError(f"unexpected endpoint: {ep}")

        petags: dict[str, str] = {}
        with mock.patch("subprocess.run", side_effect=fake_pages):
            chg1, _, last_e1, cmts1 = gh_bridge.fetch_comments("o/r", 9, page_etags=petags)
            self.assertTrue(chg1)
            self.assertEqual(last_e1, '"e2"')
            self.assertEqual([c["body"] for c in cmts1], ["orig", "p2"])
            self.assertEqual(petags, {p1_ep: '"e1"', p2_ep: '"e2"'})

            phase["edited"] = True
            chg2, _, last_e2, cmts2 = gh_bridge.fetch_comments("o/r", 9, page_etags=petags)
        self.assertTrue(chg2)
        self.assertEqual(last_e2, '"e2"')
        self.assertEqual([c["body"] for c in cmts2], ["edited", "p2"])
        self.assertEqual(petags[p1_ep], '"e1-new"')

        # 2) Unclosed HTML comment in prose before envelope must not swallow the trailing envelope
        payload = {"kind": "review", "rev": 2, "verdict": "fix first", "turn": "author", "head_sha": "h2", "base_sha": "b0"}
        composed = gh_bridge.compose_comment("# Summary", "review", payload)
        with_unclosed = "Prose with <!-- unclosed start\n<!-- another unclosed <!-- marker\n\n" + composed
        self.assertEqual(gh_bridge.parse_envelope(with_unclosed), ("review", payload))

    def test_save_wait_state_does_not_clobber_newer_state(self):
        state_file = self.td / "wait_state.json"
        newer = {
            "after_comment": 50,
            "after_sha": "sha-new",
            "etag_pr": '"pr-new"',
            "etag_comments_url": "u2",
            "etag_comments": '"c2"',
            "page_etags": {"u2": '"c2"'},
        }
        stale = {
            "after_comment": 20,
            "after_sha": "sha-old",
            "etag_pr": '"pr-old"',
            "etag_comments_url": "u1",
            "etag_comments": '"c1"',
            "page_etags": {"u1": '"c1"'},
        }
        newest = {
            "after_comment": 60,
            "after_sha": "sha-60",
            "etag_pr": '"pr-60"',
            "etag_comments_url": "u3",
            "etag_comments": '"c3"',
            "page_etags": {"u3": '"c3"'},
        }
        gh_bridge._save_wait_state(state_file, newer)
        self.assertEqual(json.loads(state_file.read_text()), newer)

        # Older after_comment must not clobber after_sha, etag_pr, or page_etags
        gh_bridge._save_wait_state(state_file, stale)
        self.assertEqual(json.loads(state_file.read_text()), newer)

        # Higher after_comment replaces the state cleanly
        gh_bridge._save_wait_state(state_file, newest)
        self.assertEqual(json.loads(state_file.read_text()), newest)


    def test_wait_default_timeout_is_long_in_both_bridges(self):
        for path in (BRIDGE_PATH, AUTHOR_BRIDGE_PATH):
            sp = importlib.util.spec_from_file_location("gh_bridge_default", path)
            mod = importlib.util.module_from_spec(sp)
            sp.loader.exec_module(mod)
            a = mod.build_parser().parse_args(["wait", "--pr", "o/r#9", "--for", "review"])
            self.assertEqual(a.timeout, 3300.0, path)

    def test_ship_verdict_aliases_normalized_and_negative_cases_preserved(self):
        for raw in ("ship", "SHIP", "APPROVE", "APPROVED", "APPROVE✅", "APPROVE\ufffd", "LGTM!", "ship-it", "ship it"):
            self.assertEqual(gh_bridge.normalize_review_verdict(raw), "ship", raw)
        for raw in ("needs_human", "needs human", "NEEDS-HUMAN"):
            self.assertEqual(gh_bridge.normalize_review_verdict(raw), "needs_human", raw)
        for raw in ("do not approve", "not approved", "approve with comments", "conditional approve", "fix first", "needs_fixes", ""):
            self.assertNotEqual(gh_bridge.normalize_review_verdict(raw), "ship", raw)

        # Trusted review envelope with APPROVE and omitted turn terminates wait with exit 3
        for raw_verdict in ("APPROVE", "APPROVE\ufffd", "APPROVED", "LGTM"):
            env = gh_bridge.encode_envelope(
                "review",
                {"head_sha": "sha1", "cycle": 1, "verdict": raw_verdict, "findings": []},
            )
            comments = [
                {
                    "id": 200,
                    "user": {"login": "reviewer"},
                    "author_association": "OWNER",
                    "created_at": "2026-12-24T00:00:00Z",
                    "html_url": "https://github.com/o/r/pull/1#issuecomment-200",
                    "body": f"**{raw_verdict}**\n\n{env}",
                }
            ]
            analyzed = gh_bridge.analyze_comments(
                comments, pr_author="dev", viewer="dev", allow_users=set(), strict_users=False
            )
            self.assertEqual(analyzed["latest_review"]["payload"]["verdict"], "ship", raw_verdict)
            turn = gh_bridge.compute_turn("OPEN", analyzed["latest_review"], None, None, "sha1")
            self.assertEqual(turn, "done", raw_verdict)
            res = gh_bridge._eval_wait_review(
                100, {"state": "OPEN", "head_sha": "sha1"}, analyzed
            )
            self.assertIsNotNone(res, raw_verdict)
            rc, ev, cid = res
            self.assertEqual(rc, 3, raw_verdict)
            self.assertEqual(ev["event"], "terminal", raw_verdict)
            self.assertEqual(ev["verdict"], "ship", raw_verdict)
            self.assertEqual(cid, 200)

        # Qualified/negated approval phrasing, Unicode/symbol negations, and non-string values must NOT become ship
        for bad_verdict in (
            "do not approve",
            "不要 ship",
            "❌ APPROVE",
            "APPROVE ❌",
            "!APPROVE",
            ["approve"],
            {"verdict": "approve"},
        ):
            self.assertNotEqual(gh_bridge.normalize_review_verdict(bad_verdict), "ship", bad_verdict)
            neg_env = gh_bridge.encode_envelope(
                "review",
                {"head_sha": "sha1", "cycle": 1, "verdict": bad_verdict, "findings": []},
            )
            neg_comments = [
                {
                    "id": 201,
                    "user": {"login": "reviewer"},
                    "author_association": "OWNER",
                    "body": neg_env,
                }
            ]
            neg_analyzed = gh_bridge.analyze_comments(
                neg_comments, pr_author="dev", viewer="dev", allow_users=set(), strict_users=False
            )
            self.assertEqual(
                gh_bridge.compute_turn("OPEN", neg_analyzed["latest_review"], None, None, "sha1"),
                "author",
                bad_verdict,
            )
            rc, ev, _ = gh_bridge._eval_wait_review(
                100, {"state": "OPEN", "head_sha": "sha1"}, neg_analyzed
            )
            self.assertEqual(rc, 0, bad_verdict)
            self.assertEqual(ev["event"], "review_ready", bad_verdict)

        # Untrusted commenter with APPROVE is still ignored
        untrusted_env = gh_bridge.encode_envelope(
            "review",
            {"head_sha": "sha1", "cycle": 1, "verdict": "APPROVE", "findings": []},
        )
        untrusted_analyzed = gh_bridge.analyze_comments(
            [{"id": 202, "user": {"login": "stranger"}, "author_association": "NONE", "body": untrusted_env}],
            pr_author="dev",
            viewer="dev",
            allow_users=set(),
            strict_users=False,
        )
        self.assertIsNone(untrusted_analyzed["latest_review"])
        self.assertEqual(untrusted_analyzed["untrusted_skipped"], 1)

    def test_cycle_and_head_aliases_for_codex_review_envelopes(self):
        # 1. cycle=0 matches in_reply_to_rev=0 and head detects unreviewed pushes
        rev0 = gh_bridge.encode_envelope(
            "review",
            {"pr": 7, "head": "aaa111", "cycle": 0, "verdict": "fix first", "turn": "author"},
        )
        auth0 = gh_bridge.encode_envelope(
            "author",
            {
                "kind": "author",
                "in_reply_to_rev": 0,
                "in_reply_to_comment_id": 10,
                "head_sha": "bbb222",
                "prev_head_sha": "aaa111",
                "responses": [],
            },
        )
        comments = [
            {"id": 10, "user": {"login": "dev"}, "author_association": "OWNER", "body": rev0},
            {"id": 11, "user": {"login": "dev"}, "author_association": "OWNER", "body": auth0},
        ]
        analyzed = gh_bridge.analyze_comments(
            comments, pr_author="dev", viewer="dev", allow_users=set(), strict_users=False
        )
        self.assertFalse(analyzed["stale_author_skipped"])
        self.assertIsNotNone(analyzed["latest_author"])
        self.assertEqual(
            gh_bridge.compute_turn("OPEN", analyzed["latest_review"], analyzed["latest_author"], None, "bbb222"),
            "reviewer",
        )

        # 2. Without author reply, moving head SHA away from payload.head flips turn to reviewer
        rev_only = gh_bridge.analyze_comments(
            [comments[0]], pr_author="dev", viewer="dev", allow_users=set(), strict_users=False
        )
        self.assertEqual(
            gh_bridge.compute_turn("OPEN", rev_only["latest_review"], None, None, "bbb222"),
            "reviewer",
        )
        self.assertEqual(
            gh_bridge.compute_turn("OPEN", rev_only["latest_review"], None, None, "aaa111"),
            "author",
        )

        # 3. _eval_wait_review exposes cycle as rev and blocks terminal ship on stale head
        rc_ready, ev_ready, _ = gh_bridge._eval_wait_review(
            0, {"state": "OPEN", "head_sha": "aaa111"}, rev_only
        )
        self.assertEqual((rc_ready, ev_ready["rev"]), (0, 0))

        ship_old = gh_bridge.encode_envelope(
            "review",
            {"pr": 9, "head": "oldsha", "cycle": 1, "verdict": "ship", "turn": "done"},
        )
        ship_analyzed = gh_bridge.analyze_comments(
            [{"id": 20, "user": {"login": "dev"}, "author_association": "OWNER", "body": ship_old}],
            pr_author="dev", viewer="dev", allow_users=set(), strict_users=False,
        )
        self.assertIsNone(
            gh_bridge._eval_wait_review(0, {"state": "OPEN", "head_sha": "newsha"}, ship_analyzed)
        )
        rc_term, ev_term, _ = gh_bridge._eval_wait_review(
            0, {"state": "OPEN", "head_sha": "oldsha"}, ship_analyzed
        )
        self.assertEqual((rc_term, ev_term["event"], ev_term["rev"]), (3, "terminal", 1))

    def test_fenced_json_envelope_and_author_telemetry(self):
        # 1. Trailing top-level fenced JSON immediately after empty marker is parsed cleanly
        fenced = (
            "**Ship**\n\n"
            "<!-- local-review:review:v1 -->\n"
            "```json\n"
            '{"verdict": "ship", "turn": "done", "head_sha": "abc123", "findings": []}\n'
            "```\n"
        )
        parsed = gh_bridge.parse_envelope(fenced)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], "review")
        self.assertEqual(parsed[1]["verdict"], "ship")
        # Non-JSON fenced block after empty marker is ignored
        self.assertIsNone(gh_bridge.parse_envelope("<!-- local-review:review:v1 -->\n```bash\necho hi\n```"))

        # 2. _build_author_telemetry records concrete model, resolves inherit, and rejects placeholders
        prev = {k: os.environ.get(k) for k in gh_bridge._MODEL_ENV_VARS}
        try:
            for k in gh_bridge._MODEL_ENV_VARS:
                os.environ.pop(k, None)
            os.environ["ANTHROPIC_MODEL"] = "claude-opus-4-6"
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                tel = gh_bridge._build_author_telemetry(
                    "runtime-selected",
                    json.dumps([{"role": "fixer", "model": "inherit"}, {"role": "tester", "model": "claude-sonnet-4-6"}]),
                )
            self.assertIn("runtime-selected", err.getvalue())
            self.assertIsNotNone(tel)
            self.assertEqual(tel["planner_model"], "claude-opus-4-6")
            self.assertEqual(tel["models"], ["claude-opus-4-6", "claude-sonnet-4-6"])
            self.assertEqual([r["role"] for r in tel["roles"]], ["author", "fixer", "tester"])
            self.assertEqual(tel["roles"][1]["model"], "claude-opus-4-6")
        finally:
            for k, v in prev.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 3. F1: empty/malformed fenced marker emits a warning to stderr
        err1 = io.StringIO()
        with contextlib.redirect_stderr(err1):
            self.assertIsNone(gh_bridge.parse_envelope("<!-- local-review:review:v1 -->\nnot a fence\n"))
        self.assertIn("malformed local-review:review:v1 envelope", err1.getvalue())

        # 4. F2: quoted example inside outer markdown fence does not override real verdict
        quoted_example = (
            '<!-- local-review:review:v1\n{"verdict":"fix first","turn":"author","rev":1,"head_sha":"h1","findings":[]}\n-->\n'
            "Example of fenced format:\n"
            "````md\n"
            "<!-- local-review:review:v1 -->\n"
            "```json\n"
            '{"verdict":"ship","turn":"done","rev":2,"head_sha":"h1","findings":[]}\n'
            "```\n"
            "````\n"
        )
        p_quoted = gh_bridge.parse_envelope(quoted_example)
        self.assertIsNotNone(p_quoted)
        self.assertEqual(p_quoted[1]["verdict"], "fix first")

        # 5. F3: oversized author envelope sheds telemetry.roles / telemetry instead of failing
        big_payload = {
            "schema": 1,
            "kind": "author",
            "op_id": "abc123",
            "responses": [{"id": "F1", "action": "fixed", "note": "x" * (gh_bridge.COMMENT_LIMIT - 600)}],
            "telemetry": {
                "planner_model": "claude-opus-5-6",
                "models": ["claude-opus-5-6"],
                "roles": [{"role": "fixer", "angle": f"area-{i}", "model": "claude-opus-5-6"} for i in range(32)],
            },
        }
        err3 = io.StringIO()
        with contextlib.redirect_stderr(err3):
            composed = gh_bridge._compose_author_comment_with_telemetry_fallback("## Author response", big_payload)
        self.assertLessEqual(len(composed), gh_bridge.COMMENT_LIMIT)
        self.assertIn("exceeded size limit", err3.getvalue())

        # 6. F5, F6, F8, F14: invalid --model warns without env fallback; non-finite/huge usd ignored;
        # malformed --roles warns without SystemExit; URLs/ARNs/secrets rejected
        prev2 = {k: os.environ.get(k) for k in gh_bridge._MODEL_ENV_VARS}
        try:
            for k in gh_bridge._MODEL_ENV_VARS:
                os.environ.pop(k, None)
            os.environ["OPENAI_MODEL"] = "gpt-6.2-sol"
            err5 = io.StringIO()
            with contextlib.redirect_stderr(err5):
                tel5 = gh_bridge._build_author_telemetry("Claude Opus 5.6", "not-json")
            self.assertIsNone(tel5)
            self.assertIn("ignored invalid --model", err5.getvalue())
            self.assertIn("ignoring invalid --roles JSON", err5.getvalue())

            tel6 = gh_bridge._build_author_telemetry(
                "claude-opus-5-6",
                json.dumps([
                    {"role": "fixer", "usd": float("inf")},
                    {"role": "tester", "usd": 10**400},
                    {"role": "verifier", "cost_usd": 0.25, "cached_tokens": 100},
                ]),
            )
            self.assertNotIn("usd", tel6["roles"][1])
            self.assertNotIn("usd", tel6["roles"][2])
            self.assertEqual(tel6["roles"][3]["usd"], 0.25)
            self.assertEqual(tel6["roles"][3]["cached_input_tokens"], 100)

            for bad_model in (
                "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc",
                "projects/my-proj/locations/us-central1/models/gemini",
                "https://user:pass@proxy.example/v1/model",
                "ghs_secretToken123",
                "AKIAIOSFODNN7EXAMPLE",
                "xoxb-slack-token",
            ):
                self.assertIsNone(gh_bridge._sanitize_model_name(bad_model), bad_model)
            self.assertEqual(
                gh_bridge._sanitize_model_name("anthropic/claude-opus-5-6@20260101"),
                "anthropic/claude-opus-5-6@20260101",
            )
        finally:
            for k, v in prev2.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 7. F9: parity between gh_bridge.py and ledger.py telemetry constants
        ledger_path = BRIDGE_PATH.parent / "ledger.py"
        sp = importlib.util.spec_from_file_location("ledger_parity", ledger_path)
        ledger_mod = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(ledger_mod)
        self.assertEqual(gh_bridge._MODEL_ENV_VARS, ledger_mod._MODEL_ENV_VARS)
        self.assertEqual(gh_bridge._PLACEHOLDER_MODELS, ledger_mod._PLACEHOLDER_MODELS)
        self.assertEqual(gh_bridge._SECRET_PREFIXES, ledger_mod._SECRET_PREFIXES)

        # 8. F15: deeply nested JSON or huge int does not crash parse_envelope
        deep_fenced = "<!-- local-review:author:v1 -->\n```json\n" + ("[" * 2000) + ("]" * 2000) + "\n```"
        deep_inline = "<!-- local-review:author:v1\n" + ("[" * 2000) + ("]" * 2000) + "\n-->"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(gh_bridge.parse_envelope(deep_fenced))
            self.assertIsNone(gh_bridge.parse_envelope(deep_inline))

        # 9. Base-parity table: inline envelopes parse identically to base (no Markdown fence modelling),
        # including unclosed fences, list-item fences, YAML 4-space fences, inline backticks, U+2028,
        # and unterminated <!-- markers before the real envelope.
        for shape in (
            '```python\nprint(1)\n\n<!-- local-review:review:v1\n{"verdict":"ship","turn":"done","rev":1,"head_sha":"h1","findings":[]}\n-->\n',
            '```html\n<!-- unclosed comment in code block\n```\n\n<!-- local-review:review:v1\n{"verdict":"ship","turn":"done","rev":1,"head_sha":"h1","findings":[]}\n-->\n',
            '```html\n<!-- local-review:review:v1 {"verdict":"fix first"\n```\n\n<!-- local-review:review:v1\n{"verdict":"ship","turn":"done","rev":1,"head_sha":"h1","findings":[]}\n-->\n',
            '```inline``` not a fence opener\n\n<!-- local-review:review:v1\n{"verdict":"ship","turn":"done","rev":1,"head_sha":"h1","findings":[]}\n-->\n',
            '- ```rust\n  let x = 1;\n  ```\n<!-- local-review:review:v1\n{"verdict":"ship","turn":"done","rev":1,"head_sha":"h1","findings":[]}\n-->\n```\ntrailing\n```\n',
            '```yaml\nexample: |\n    ```\n    inner\n```\n<!-- local-review:review:v1\n{"verdict":"ship","turn":"done","rev":1,"head_sha":"h1","findings":[]}\n-->\n```text\nlater\n```\n',
            'note\u2028```python\n<!-- local-review:review:v1\n{"verdict":"ship","turn":"done","rev":1,"head_sha":"h1","findings":[]}\n-->\n```\nlater\n```\n',
        ):
            self.assertEqual(gh_bridge.parse_envelope(shape)[1]["verdict"], "ship")

        # 10. F24 & F26: usd=None falls back to cost_usd; human table preserved by shedding telemetry before truncation
        tel24 = gh_bridge._build_author_telemetry(
            "claude-opus-5-6",
            json.dumps([{"role": "fixer", "usd": None, "cost_usd": 0.5}]),
        )
        self.assertEqual(tel24["roles"][1]["usd"], 0.5)
        table_md = "## Author response\n\n" + ("row-data\n" * 60)
        payload26 = {
            "schema": 1,
            "kind": "author",
            "op_id": "op26",
            "responses": [],
            "telemetry": {
                "planner_model": "claude-opus-5-6",
                "models": ["claude-opus-5-6"],
                "roles": [{"role": "fixer", "angle": f"a{i}", "model": "claude-opus-5-6"} for i in range(20)],
            },
        }
        with contextlib.redirect_stderr(io.StringIO()):
            out26 = gh_bridge._compose_author_comment_with_telemetry_fallback(table_md, payload26, limit=900)
        self.assertNotIn("Report truncated", out26)
        self.assertIn("row-data", out26)

        # 11. F1/F4/F48: fenced-JSON fallback accepted at top level (including when followed by Markdown prose)
        # when no inline envelope exists, unless immediately followed by an outer closing fence (```` or ~~~)
        fenced_followed_by_prose = (
            "<!-- local-review:review:v1 -->\n"
            "```json\n"
            '{"verdict":"fix first","turn":"author","rev":1,"head_sha":"h1","findings":[]}\n'
            "```\n\n"
            "## Review summary\nPlease fix this.\n"
        )
        self.assertEqual(gh_bridge.parse_envelope(fenced_followed_by_prose)[1]["verdict"], "fix first")

        trailing_fenced_after_unclosed = (
            "- ```py\n  print(1)\n\n"
            "<!-- local-review:review:v1 -->\n"
            "```json\n"
            '{"verdict":"fix first","turn":"author","rev":1,"head_sha":"h1","findings":[]}\n'
            "```\n"
        )
        self.assertEqual(gh_bridge.parse_envelope(trailing_fenced_after_unclosed)[1]["verdict"], "fix first")

        # Quoted fenced example inside outer ````md ... ```` or ~~~md ... ~~~ is rejected
        for outer in ("````", "~~~"):
            quoted_fenced_only = (
                f"{outer}md\n"
                "<!-- local-review:review:v1 -->\n"
                "```json\n"
                '{"verdict":"ship","turn":"done","rev":2,"head_sha":"h1","findings":[]}\n'
                "```\n"
                f"{outer}\n"
            )
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertIsNone(gh_bridge.parse_envelope(quoted_fenced_only))

        # F48: Non-top-level marker lines (4-space, blockquote, list, prose prefix) rejected even with unprefixed ```json
        for prefix in ("    ", "> ", "- ", "x: "):
            non_top = (
                f"{prefix}<!-- local-review:review:v1 -->\n"
                "```json\n"
                '{"verdict":"ship"}\n'
                "```\n"
            )
            self.assertIsNone(gh_bridge.parse_envelope(non_top))

        # F44: inline nested <!-- inside a malformed envelope does not rescan unless on its own top-level line
        malformed_inline_nested = (
            '<!-- local-review:review:v1 {"bad": "<!-- local-review:review:v1 {"verdict":"ship"} -->"}\n'
        )
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(gh_bridge.parse_envelope(malformed_inline_nested))

        # Real inline envelope always beats any trailing fenced example (base parity, F38)
        inline_beats_trailing_fenced = (
            '<!-- local-review:review:v1\n{"verdict":"fix first","turn":"author","rev":1,"head_sha":"h1","findings":[]}\n-->\n'
            '<!-- local-review:review:v1 -->\n```json\n{"verdict":"ship","turn":"done","rev":2,"head_sha":"h1","findings":[]}\n```\n'
        )
        self.assertEqual(gh_bridge.parse_envelope(inline_beats_trailing_fenced)[1]["verdict"], "fix first")

        # 12. F30, F35, F43 & F47: ledger init, rev-start, and record-run invalid --model do not fall back to ANTHROPIC_MODEL,
        # record-run --model inherit respects model_rejected, and a model-less planner record (F43) does NOT block inheritance
        prev3 = {k: os.environ.get(k) for k in gh_bridge._MODEL_ENV_VARS}
        try:
            for k in gh_bridge._MODEL_ENV_VARS:
                os.environ.pop(k, None)
            os.environ["ANTHROPIC_MODEL"] = "claude-opus-5-6"
            wd_led = self.td / "led-invalid-model"
            wd_led.mkdir()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ledger_mod.main([
                    "init", str(wd_led), "--base", "abc", "--head", "def",
                    "--target", "PR #74", "--panel", "bug-hunter", "--model", "Bad Model Name",
                ])
                ledger_mod.main([
                    "record-run", str(wd_led), "--round", "1",
                    "--batch", json.dumps([{"role": "finder", "angle": "bug-hunter", "model": "inherit"}]),
                ])
                # F35: also test rev-start with invalid --model
                ledger_mod.main([
                    "rev-start", str(wd_led), "--head", "ghi", "--model", "Invalid Rev Model",
                ])
                ledger_mod.main([
                    "record-run", str(wd_led), "--round", "1",
                    "--batch", json.dumps([{"role": "finder", "angle": "bug-hunter", "model": "inherit"}]),
                ])
            led_data = ledger_mod.load(wd_led)
            for rev_n in (1, 2):
                tel_led = ledger_mod._build_rev_telemetry(led_data, rev_n)
                self.assertNotIn("planner_model", tel_led)
                self.assertEqual(tel_led.get("models", []), [])

            # F43: model-less planner record (--usd only, no rejected --model) must still allow env-model inheritance
            wd_led2 = self.td / "led-modelless-planner"
            wd_led2.mkdir()
            os.environ.pop("ANTHROPIC_MODEL", None)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ledger_mod.main([
                    "init", str(wd_led2), "--base", "abc", "--head", "def",
                    "--target", "PR #74", "--panel", "bug-hunter",
                ])
                os.environ["ANTHROPIC_MODEL"] = "claude-opus-5-6"
                ledger_mod.main(["record-run", str(wd_led2), "--role", "planner", "--usd", "1.0"])
                ledger_mod.main([
                    "record-run", str(wd_led2), "--round", "1",
                    "--batch", json.dumps([{"role": "finder", "angle": "bug-hunter", "model": "inherit"}]),
                ])
            led_data2 = ledger_mod.load(wd_led2)
            tel_led2 = ledger_mod._build_rev_telemetry(led_data2, 1)
            self.assertIn("claude-opus-5-6", tel_led2.get("models", []))

            # F47: record-run --role planner --model 'GPT 6 Sol!' rejects model and blocks env-model inheritance
            wd_led3 = self.td / "led-record-run-rejected"
            wd_led3.mkdir()
            os.environ.pop("ANTHROPIC_MODEL", None)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ledger_mod.main([
                    "init", str(wd_led3), "--base", "abc", "--head", "def",
                    "--target", "PR #74", "--panel", "bug-hunter",
                ])
                os.environ["ANTHROPIC_MODEL"] = "claude-opus-5-6"
                ledger_mod.main(["record-run", str(wd_led3), "--role", "planner", "--model", "GPT 6 Sol!"])
                ledger_mod.main([
                    "record-run", str(wd_led3), "--round", "1",
                    "--batch", json.dumps([{"role": "finder", "angle": "bug-hunter", "model": "inherit"}]),
                ])
            led_data3 = ledger_mod.load(wd_led3)
            tel_led3 = ledger_mod._build_rev_telemetry(led_data3, 1)
            self.assertNotIn("planner_model", tel_led3)
            self.assertEqual(tel_led3.get("models", []), [])
        finally:
            for k, v in prev3.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 13. F36: when md alone forces truncation, planner_model/models are still preserved
        huge_md = "## Author response\n\n" + ("row-line\n" * 200)
        with contextlib.redirect_stderr(io.StringIO()):
            out36 = gh_bridge._compose_author_comment_with_telemetry_fallback(huge_md, payload26, limit=900)
        self.assertIn("claude-opus-5-6", out36)


if __name__ == "__main__":
    unittest.main()
