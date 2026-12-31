import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ws


class TestWs(unittest.TestCase):
    def test_validate_feature_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(ws.validate_feature_name("my-feat", root=root), (root / "my-feat").resolve())
            for bad in ("", ".", "..", "a/b", "../escape", ".hidden", "_shared"):
                with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                    ws.validate_feature_name(bad, root=root)

    def test_normalize_repo_name(self):
        cases = {
            "https://github.com/org/DEMO7-TaskService.git": "task-service",
            "git@github.com:org/DEMO7-TaskService-Facade.git": "task-service-facade",
            "DEMO7-CacheClient-CPP": "cache-client-cpp",
            "my_cool_repo": "my-cool-repo",
        }
        with patch.dict(os.environ, {"WS_REPO_PREFIXES": "DEMO7"}):
            for raw, expected in cases.items():
                self.assertEqual(ws.normalize_repo_name(raw), expected)

    def test_normalize_repo_prefix_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ws.normalize_repo_name("DEMO7-TaskService"), "demo7-task-service")
        with patch.dict(os.environ, {"WS_REPO_PREFIXES": "ACME, DEMO7"}):
            self.assertEqual(ws.normalize_repo_name("demo7-TaskService"), "task-service")
            self.assertEqual(ws.normalize_repo_name("ACME_CacheClient"), "cache-client")

    def test_jira_url_requires_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ws.jira_base_url(), "")
        with patch.dict(os.environ, {"WS_JIRA_URL": " https://jira.example.com/ "}):
            self.assertEqual(ws.jira_base_url(), "https://jira.example.com")

    def test_create_scan_and_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = ws.create_workspace("feat-alpha", description="First feature", owner="ai", state="active", root=root)
            self.assertTrue((p / "logs").is_dir())
            self.assertTrue((p / "workspace.json").is_file())

            # Create an untracked dir with a git repo
            legacy = root / "legacy-work"
            repo = legacy / "demo-repo"
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)

            # Ignored _shared dir
            (root / "_shared").mkdir()

            items = ws.scan_workspaces(root)
            names = [i.name for i in items]
            self.assertEqual(names, ["feat-alpha", "legacy-work"])
            self.assertEqual(items[0].state, "active")
            self.assertEqual(items[0].created_by, "ai")
            self.assertEqual(items[1].state, "untracked")
            self.assertEqual(len(items[1].repos), 1)

            # Edit manifest
            ws.save_manifest(p, description="Updated", created_by="human", state="review", prs=["#42"])
            mf = json.loads((p / "workspace.json").read_text())
            self.assertEqual(mf["state"], "review")
            self.assertEqual(mf["created_by"], "human")
            self.assertEqual(mf["prs"], ["#42"])

    def test_detail_targets_order_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = ws.create_workspace("multi", description="Multi repo", root=root)
            repo = p / "task-service"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (p / "notes").mkdir()

            items = ws.scan_workspaces(root)
            sessions = [("abcdef12-3456", "2026-12-11", "Fix cache bug")]
            targets = ws.detail_targets(items[0], sessions=sessions)
            groups = [t[0] for t in targets]
            actions = [t[2] for t in targets]
            self.assertEqual(groups, ["repos", "logs", "dirs", "sessions"])
            self.assertEqual(actions, [repo, p / "logs", p / "notes", f"RESUME:abcdef12-3456:{p}"])

    def test_resolve_pr_link(self):
        repos = [
            ws.RepoInfo(
                name="build",
                path=Path("/tmp/build"),
                remote_slug="example-org/DEMO7-Build",
                remote_host="github.example.com",
            )
        ]
        self.assertEqual(
            ws.resolve_pr_link("https://github.example.com/example-org/DEMO7-Build/pull/42", repos),
            ("DEMO7-Build#42", "https://github.example.com/example-org/DEMO7-Build/pull/42"),
        )
        self.assertEqual(
            ws.resolve_pr_link("example-org/DEMO7-Build#42", repos),
            ("DEMO7-Build#42", "https://github.example.com/example-org/DEMO7-Build/pull/42"),
        )
        self.assertEqual(
            ws.resolve_pr_link("#42", repos),
            ("#42", "https://github.example.com/example-org/DEMO7-Build/pull/42"),
        )

    def test_extract_jira_keys(self):
        item = ws.WorkspaceItem(
            name="demo7-101-cache-client",
            path=Path("/tmp/x"),
            kind="feature",
            description="Fixes DEMO7-102 and DEMO7QA-103 (dup demo7-101)",
            repos=[ws.RepoInfo(name="a", path=Path("/tmp/x/a"), branch="fix/DATA-104-queue")],
        )
        self.assertEqual(ws.extract_jira_keys(item), ["DEMO7-101", "DEMO7-102", "DEMO7QA-103", "DATA-104"])

    def test_extract_generic_jira_keys(self):
        item = ws.WorkspaceItem(
            name="app-12-cache",
            path=Path("/unused"),
            kind="feature",
            description="APP-12, OPS2-34, X-5; reject 123-4 and APP-12suffix",
        )
        self.assertEqual(ws.extract_jira_keys(item), ["APP-12", "OPS2-34", "X-5"])

    def test_find_latest_log_and_format_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            self.assertIsNone(ws.find_latest_log(p))
            logs = p / "logs"
            logs.mkdir()
            f1 = logs / "old.log"
            f2 = logs / "new.log"
            f1.write_text("old")
            f2.write_text("new")
            import os
            os.utime(f1, (1000, 1000))
            os.utime(f2, (2000, 2000))
            self.assertEqual(ws.find_latest_log(p), f2)
        self.assertEqual(ws.format_size(512), "512B")
        self.assertEqual(ws.format_size(2 * 1024 * 1024), "2M")
        self.assertEqual(ws.format_size(int(1.5 * 1024**3)), "1.5G")

    def test_match_repo_prs(self):
        r1 = ws.RepoInfo(name="build", path=Path("/tmp/ws/build"), remote_slug="example-org/DEMO7-Build", remote_host="github.example.com")
        r2 = ws.RepoInfo(name="package-store", path=Path("/tmp/ws/package-store"), remote_slug="example-org/package-store", remote_host="github.example.com")
        item = ws.WorkspaceItem(
            name="ci",
            path=Path("/tmp/ws"),
            kind="feature",
            repos=[r1, r2],
            prs=[
                "https://github.example.com/example-org/DEMO7-Build/pull/42",
                "https://github.example.com/example-org/other/pull/99",
            ],
            pr_states={"https://github.example.com/example-org/DEMO7-Build/pull/42": "DRAFT"},
        )
        by_repo, unmatched = ws.match_repo_prs(item)
        self.assertEqual(by_repo, {r1.path: [("#42", "https://github.example.com/example-org/DEMO7-Build/pull/42", "DRAFT")]})
        self.assertEqual(len(unmatched), 1)
        self.assertEqual(unmatched[0][0], "other#99")

    def test_plan_progress_and_scaffold(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            self.assertFalse(ws.parse_plan_progress(p).exists)
            c_spec, c_plan = ws.scaffold_factory_docs(p, name="demo", description="Test", jira_keys=["DEMO7-123"])
            self.assertTrue(c_spec and c_plan)
            # Never overwrite existing docs
            self.assertEqual(ws.scaffold_factory_docs(p, name="demo"), (False, False))

            (p / "PLAN.md").write_text(
                "# Plan\n\n## Tasks\n"
                "- [x] Step 1\n"
                "- [X] Step 2\n"
                "- [ ] Step 3\n\n"
                "## Detours & Side Investigations\n"
                "- [x] Resolved detour\n"
                "- [ ] Open detour\n",
                encoding="utf-8",
            )
            prog = ws.parse_plan_progress(p)
            self.assertTrue(prog.exists)
            self.assertEqual((prog.done, prog.total, prog.detours), (2, 3, 1))
            self.assertEqual(prog.next_task, "Step 3")
            self.assertEqual(ws.render_progress_bar(2, 4, width=4), "[██░░]")

    def test_detect_current_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            sub = root / "my-feat" / "task-service" / "src"
            sub.mkdir(parents=True)
            self.assertEqual(ws.detect_current_workspace(root, sub), "my-feat")
            self.assertEqual(ws.detect_current_workspace(root, root / "my-feat"), "my-feat")
            self.assertIsNone(ws.detect_current_workspace(root, root))
            self.assertIsNone(ws.detect_current_workspace(root, Path(tmp)))

    def test_shift_select_and_unselect(self):
        app = ws.WorkspaceTUI(Path("/tmp"))
        app.filtered = [
            ws.WorkspaceItem(name=f"w{i}", path=Path(f"/tmp/w{i}"), kind="feature") for i in range(4)
        ]
        app.selected = 0
        app._shift_select(1)  # 0 -> 1, marks w0, w1
        self.assertEqual((app.selected, app.marked), (1, {"w0", "w1"}))
        app._shift_select(1)  # 1 -> 2, marks w2
        self.assertEqual((app.selected, app.marked), (2, {"w0", "w1", "w2"}))
        app._shift_select(-1)  # reverse 2 -> 1, unmarks w2
        self.assertEqual((app.selected, app.marked), (1, {"w0", "w1"}))
        app._shift_select(-1)  # reverse 1 -> 0, unmarks w1
        self.assertEqual((app.selected, app.marked), (0, {"w0"}))
        app._shift_select(-1)  # at boundary 0, toggles w0 off
        self.assertEqual((app.selected, app.marked), (0, set()))

    def test_fork_detours(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Path(tmp)
            s1 = st / "sess-1"
            s1.mkdir()
            (s1 / "workspace.yaml").write_text("id: sess-1\nfork_count: 2\n", encoding="utf-8")
            s2 = st / "sess-2"
            s2.mkdir()
            (s2 / "workspace.yaml").write_text("id: sess-2\nfork_count: 0\n", encoding="utf-8")

            sessions = {"demo": [("sess-1", "2026-12-11", "Main"), ("sess-2", "2026-12-11", "Other")]}
            forks = ws.load_session_forks(sessions, state_dir=st)
            self.assertEqual(forks, {"sess-1": 2})

            item = ws.WorkspaceItem(
                name="demo",
                path=st / "demo",
                kind="feature",
                repos=[ws.RepoInfo(name="task-service", path=st / "demo/ps", branch="feat/a", extra_branches=["fix/detour"])],
                fork_workspaces=["demo-side-exp"],
            )
            total, parts = ws.detect_fork_detours(item, sessions["demo"], forks)
            self.assertEqual(total, 4)
            self.assertTrue(any("2 AI forks" in p for p in parts))
            self.assertTrue(any("1 branch" in p for p in parts))
            self.assertTrue(any("demo-side-exp" in p for p in parts))

    def test_graphify_save_and_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            src_repo = root / "feat-a" / "task-service"
            (src_repo / ".git" / "info").mkdir(parents=True)
            (src_repo / "graphify-out").mkdir()
            (src_repo / "graphify-out" / "graph.json").write_text('{"nodes": []}', encoding="utf-8")
            (src_repo / "graphify-out" / ".graphify_root").write_text(str(src_repo), encoding="utf-8")

            key, base_dst = ws.save_graphify_base(src_repo, root=root)
            self.assertEqual(key, "task-service")
            self.assertTrue((base_dst / "graph.json").is_file())
            self.assertFalse((base_dst / ".graphify_root").exists())
            self.assertIn("graphify-out/", (src_repo / ".git" / "info" / "exclude").read_text())

            dst_repo = root / "feat-b" / "task-service"
            (dst_repo / ".git" / "info").mkdir(parents=True)
            ok, _ = ws.seed_graphify_repo(dst_repo, root=root)
            self.assertTrue(ok)
            self.assertEqual(
                (dst_repo / "graphify-out" / ".graphify_root").read_text().strip(),
                str(dst_repo.resolve()),
            )
            self.assertIn("graphify-out/", (dst_repo / ".git" / "info" / "exclude").read_text())
            # Must not overwrite existing graphify-out without force=True
            ok2, _ = ws.seed_graphify_repo(dst_repo, root=root)
            self.assertFalse(ok2)

    def test_archive_and_delete_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            feat = root / "old-feat"
            (feat / "task-service" / ".git").mkdir(parents=True)
            (feat / "task-service" / "Main.java").write_text("class Main {}", encoding="utf-8")
            (feat / "logs").mkdir()
            (feat / "logs" / "run.log").write_text("log data", encoding="utf-8")
            (feat / "docs").mkdir()
            (feat / "docs" / "design.md").write_text("# Design\n", encoding="utf-8")
            (feat / "workspace.json").write_text('{"state": "merged", "description": "Done"}\n', encoding="utf-8")
            (feat / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
            (feat / "PLAN.md").write_text("# Plan\n- [x] Done\n", encoding="utf-8")
            (feat / "notes.txt").write_text("my notes\n", encoding="utf-8")

            arch_dir, count = ws.archive_and_delete_workspace("old-feat", root=root)
            self.assertFalse(feat.exists())
            self.assertIsNotNone(arch_dir)
            self.assertEqual(count, 5)
            self.assertTrue((arch_dir / "workspace.json").is_file())
            self.assertTrue((arch_dir / "SPEC.md").is_file())
            self.assertTrue((arch_dir / "PLAN.md").is_file())
            self.assertTrue((arch_dir / "notes.txt").is_file())
            self.assertTrue((arch_dir / "docs" / "design.md").is_file())
            self.assertFalse((arch_dir / "task-service").exists())
            self.assertFalse((arch_dir / "logs").exists())
            archived_mf = json.loads((arch_dir / "workspace.json").read_text(encoding="utf-8"))
            self.assertEqual(archived_mf["state"], "archived")
            self.assertEqual(archived_mf["final_state"], "merged")
            self.assertIn("archived_at", archived_mf)

            # Archived workspace is discovered by scan_workspaces, hidden by default in TUI, shown with show_archived=True
            scanned = ws.scan_workspaces(root)
            self.assertEqual(len(scanned), 1)
            self.assertEqual(scanned[0].name, "old-feat")
            self.assertEqual(scanned[0].state, "archived")
            self.assertEqual(scanned[0].kind, "archived")

            tui = ws.WorkspaceTUI(root)
            tui.all_items = scanned
            tui.apply_filter()
            self.assertEqual(tui.filtered, [])
            tui.show_archived = True
            tui.apply_filter()
            self.assertEqual([w.name for w in tui.filtered], ["old-feat"])

    def test_reopen_archived_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            # Create a bare remote repo to clone from
            remote = Path(tmp) / "remotes" / "DEMO7-TaskService.git"
            remote.mkdir(parents=True)
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)

            # Seed an initial commit via a temporary clone
            seed_clone = Path(tmp) / "task-service"
            subprocess.run(["git", "clone", str(remote), str(seed_clone)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed_clone), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(seed_clone), "config", "user.name", "Test"], check=True)
            (seed_clone / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed_clone), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(seed_clone), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(seed_clone), "push", "origin", "HEAD"], check=True, capture_output=True)

            # Save a shared graphify base for task-service
            (seed_clone / "graphify-out").mkdir()
            (seed_clone / "graphify-out" / "graph.json").write_text('{"nodes": []}', encoding="utf-8")
            ws.save_graphify_base(seed_clone, root=root)

            # Create live feature workspace with a clone of remote + docs
            feat = root / "reopen-me"
            feat.mkdir(parents=True)
            subprocess.run(["git", "clone", str(remote), str(feat / "task-service")], check=True, capture_output=True)
            (feat / "workspace.json").write_text('{"state": "merged", "description": "Done"}\n', encoding="utf-8")
            (feat / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
            (feat / "PLAN.md").write_text("# Plan\n- [x] Done\n", encoding="utf-8")

            arch_dir, _ = ws.archive_and_delete_workspace("reopen-me", root=root)
            self.assertFalse(feat.exists())
            archived_mf = json.loads((arch_dir / "workspace.json").read_text(encoding="utf-8"))
            self.assertEqual(len(archived_mf["archived_repos"]), 1)
            self.assertEqual(archived_mf["archived_repos"][0]["name"], "task-service")

            # Now re-open it
            restored, cloned, seeded, warns = ws.reopen_archived_workspace("reopen-me", root=root)
            self.assertEqual(restored, feat)
            self.assertTrue((feat / "SPEC.md").is_file())
            self.assertTrue((feat / "PLAN.md").is_file())
            self.assertTrue((feat / "logs").is_dir())
            self.assertEqual(cloned, ["task-service"])
            self.assertEqual(seeded, ["task-service"])
            self.assertEqual(warns, [])
            self.assertTrue((feat / "task-service" / "graphify-out" / "graph.json").is_file())
            self.assertFalse(arch_dir.exists())
            live_mf = json.loads((feat / "workspace.json").read_text(encoding="utf-8"))
            self.assertEqual(live_mf["state"], "active")
            self.assertIn("reopened_at", live_mf)


if __name__ == "__main__":
    unittest.main()
