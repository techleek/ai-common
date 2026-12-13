import contextlib
import importlib.util
import io
import json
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
                ep = cmd[3] if len(cmd) > 3 else ""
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
            ep = cmd[3]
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
            ep = cmd[3]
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
            ep = cmd[3]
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

        # 4) --for push settle debounce & --for author head-lag sync
        push_ticks = iter([0.0, 0.0, 0.0, 0.5, 0.5, 2.5, 2.5])
        def fake_push(cmd, **kw):
            ep = cmd[3]
            if ep == "user":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", {"login": "revbot"}), "")
            return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_pushed), "")

        with mock.patch("subprocess.run", side_effect=fake_push), mock.patch("time.monotonic", side_effect=lambda: next(push_ticks, 5.0)), mock.patch("time.sleep"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_p = gh_bridge.main([
                    "wait", "--pr", "o/r#9", "--for", "push", "--after-sha", "h1", "--settle", "2", "--interval", "1", "--timeout", "10"
                ])
        self.assertEqual(rc_p, 0)
        self.assertEqual(json.loads(buf.getvalue())["event"], "push_ready")

        # Author comment arrives before PR head ref updates, then PR head catches up
        author_msg = gh_bridge.compose_comment("fixed", "author", {
            "kind": "author", "in_reply_to_rev": 1, "head_sha": "h2", "prev_head_sha": "h1", "responses": []
        })
        pr_calls = {"n": 0}
        def fake_author_lag(cmd, **kw):
            ep = cmd[3]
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

        # Missing note/evidence for disagree -> fails cleanly
        bad_resp = self.td / "bad.json"
        bad_resp.write_text(json.dumps([{"id": "F1", "action": "disagree"}]))
        with self.assertRaises(SystemExit):
            gh_bridge.main([
                "post-author", "--pr", "o/r#5", "--responses-json", str(bad_resp),
                "--in-reply-to-rev", "1", "--in-reply-to-comment", "999", "--head", "h2",
            ])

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

        def fake_clean(cmd, **kw):
            if cmd[0] == "gh":
                return subprocess.CompletedProcess(cmd, 0, _http_resp("HTTP/2.0 200 OK", pr_json), "")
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

    def test_wait_zero_comments_uses_etag_without_uncached_refetch(self):
        pr_open = {
            "number": 11, "html_url": "https://github.com/o/r/pull/11", "state": "open", "merged": False,
            "user": {"login": "alice"}, "base": {"ref": "main", "sha": "b0"}, "head": {"ref": "feat", "sha": "h1"},
        }
        comment_calls = []

        def fake_subproc(cmd, **kw):
            ep = cmd[3]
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
            self.assertEqual(gh_bridge.resolve_pr_target(None, None), ("o/r", 77))
            self.assertEqual(gh_bridge.resolve_pr_target("#42", "other/repo"), ("other/repo", 42))
            self.assertEqual(gh_bridge.resolve_pr_target("#42", None), ("o/r", 42))
        with self.assertRaises(gh_bridge.GhError):
            gh_bridge.resolve_pr_target("#nope", "o/r")


if __name__ == "__main__":
    unittest.main()
