"""Malformed, oversized or surprising input: tools finish, stay inside their paths and say what they skipped."""

import gzip
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path[:0] = [str(ROOT / "hooks"), str(SCRIPTS)]

import aws_catalog as aws  # noqa: E402
import codemap_graphify_mcp as mcp  # noqa: E402
import graph_builder as gb  # noqa: E402
import graph_of_graphs as gog  # noqa: E402
import graph_registry as reg  # noqa: E402
import k8s_graphify_extract as k8s  # noqa: E402
import manifest_deps as deps  # noqa: E402
import noise_gate  # noqa: E402
import safe_io  # noqa: E402
import semantic_edit as edit  # noqa: E402
import semantic_query as sq  # noqa: E402
import state_graph as sg  # noqa: E402
import well_architected_audit as waa  # noqa: E402


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(repo), *args],
                   check=True, capture_output=True)  # fmt: skip


def make_repo(path):
    path.mkdir()
    git(path, "init", "-q")
    (path / "a.py").write_text("x = 1\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "one")
    return path


def run_script(name, *args, **kw):
    return subprocess.run([sys.executable, str(SCRIPTS / name), *map(str, args)],
                          capture_output=True, text=True, timeout=60, **kw)  # fmt: skip


# --- git configuration that travels with a checkout


def test_filters_are_found_in_included_and_worktree_config(tmp_path):
    included, worktree = make_repo(tmp_path / "a"), make_repo(tmp_path / "b")
    (included / ".git" / "extra").write_text('[filter "z"]\n\tclean = cat\n')
    git(included, "config", "include.path", "extra")
    git(worktree, "config", "extensions.worktreeConfig", "true")
    (worktree / ".git" / "config.worktree").write_text('[filter "z"]\n\tclean = cat\n')
    for repo in (included, worktree):
        with pytest.raises(ValueError):
            sq.diff_command("HEAD", str(repo))


def test_filters_from_the_users_own_config_are_allowed(tmp_path, monkeypatch):
    (tmp_path / "global").write_text('[filter "lfs"]\n\tclean = cat\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global"))
    assert not safe_io.has_local_filters(make_repo(tmp_path / "r"))


def test_diff_does_not_enter_submodules(tmp_path):
    marker, repo = tmp_path / "ran", make_repo(tmp_path / "r")
    sub = make_repo(repo / "sub")
    git(repo, "add", "sub")
    git(repo, "commit", "-qm", "two")
    git(sub, "config", "filter.z.clean", f"touch {marker}; cat")
    (sub / ".gitattributes").write_text("* filter=z\n")
    (sub / "a.py").write_text("x = 22\n")
    subprocess.run(sq.diff_command("HEAD", str(repo)), capture_output=True, env=safe_io.git_env())
    assert not marker.exists()


@pytest.mark.parametrize("what,missing", [("log", "tree:0"), ("diff", "blob:none")])
def test_a_partial_clone_does_not_start_its_fetch_program(tmp_path, monkeypatch, what, missing):
    marker, origin, clone = tmp_path / "ran", make_repo(tmp_path / "o"), tmp_path / "c"
    git(origin, "config", "uploadpack.allowFilter", "true")
    subprocess.run(["git", "clone", "-q", "--no-checkout", f"--filter={missing}", f"file://{origin}", str(clone)],
                   check=True, capture_output=True)  # fmt: skip
    git(clone, "config", "remote.origin.uploadpack", f"touch {marker}; git-upload-pack")
    if what == "log":
        gb.mine_git_cochanges(str(clone))
    else:
        (clone / "a.py").write_text("x = 9\n")
        (tmp_path / "g.json").write_text('{"nodes": {}, "edges": []}')
        run_script("semantic_query.py", "--graph", tmp_path / "g.json", "diff-impact", cwd=clone)
    assert not marker.exists()


# --- work stays proportional to input


@pytest.mark.parametrize("fn,text", [
    (deps.parse_pyproject, "dependencies=[" * 70_000),
    (deps.parse_gomod, "a." * 200_000),
    (deps.parse_bazel_gradle, '"a.' + "a." * 200_000),
    (deps.parse_cmake, "\n" * 300_000),
    (deps.parse_pom, "<?xml" * 200_000),
    (lambda t: safe_io.is_secret("x", t), "token-" * 30_000),
    (lambda t: k8s.redact({"x": t}), "http://" * 30_000),
    (lambda t: sg._TFVAR_LINE.match(t), "a = x" + " " * 100_000 + "x"),
])  # fmt: skip
def test_patterns_do_not_backtrack(fn, text):
    started = time.perf_counter()
    fn(text)
    assert time.perf_counter() - started < 5  # each took minutes before


def test_manifest_parsers_keep_their_results():
    assert deps.parse_gomod("module a.io/x\nrequire b.io/y v1.2.3\nrequire (\n\tc.io/z/v2 v2.0.0 // indirect\n)\n") == (
        {"a.io/x"}, {"b.io/y", "c.io/z/v2"})  # fmt: skip
    pyproject = '[project]\nname = "a"\ndependencies = [\n "b>=1",\n "c_d"\n]\n'
    assert deps.parse_pyproject(pyproject) == ({"a"}, {"b", "c-d"})
    assert deps.parse_bazel_gradle("implementation 'com.g:art:1.0'\nx 'nodots:y'")[1] == {"com.g:art"}


@pytest.mark.parametrize("text", ["[1]", "{", '{"dependencies": [1]}', "[" * 100_000])
def test_odd_package_json_is_skipped(text):
    assert deps.parse_package_json(text) == (set(), set())


def test_tfvars_values_lose_trailing_space(tmp_path):
    (tmp_path / "dev.tfvars").write_text('size = "x"  \n')
    assert sg._load_layer_file(tmp_path / "dev.tfvars") == {"size": '"x"'}


def test_manifest_alias_bomb_is_skipped(tmp_path):
    rows = ["a0: &a0 [x,x,x,x,x,x,x,x,x,x]"]
    rows += [f"a{i}: &a{i} [{','.join([f'*a{i - 1}'] * 10)}]" for i in range(1, 9)]
    path = tmp_path / "m.yaml"
    path.write_text("\n".join([*rows, "apiVersion: v1", "kind: Service", "metadata: {name: *a8}"]))
    assert k8s._parse_manifest_targets(path) == []


def test_registry_refuses_a_graph_that_unpacks_too_far(tmp_path, monkeypatch):
    monkeypatch.setattr(reg, "MAX_GRAPH_BYTES", 1000)
    store = reg.LocalStore(tmp_path / "s")
    store.put("graphs/a/1/graph.json.gz", gzip.compress(b"0" * 5000))
    with pytest.raises(reg.StoreError):
        reg.fetch_graph(store, "a", "1", tmp_path / "c")
    assert not [p for p in (tmp_path / "c").rglob("*") if p.is_file()]


# --- malformed records


def test_malformed_kubernetes_objects_are_skipped_and_reported(capsys):
    good = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "ok", "namespace": "n"}}
    bad = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "a"},
           "spec": {"template": {"spec": {"containers": ["x"]}}}}  # fmt: skip
    assert k8s.usable_objects([good, bad, "text", None]) == [good]
    assert capsys.readouterr().err.count("skipped malformed object") == 3


def test_a_bad_selector_does_not_break_other_objects():
    def make(kind, spec):
        return {"apiVersion": "v1", "kind": kind, "metadata": {"name": kind.lower(), "namespace": "n"}, "spec": spec}

    good = make("Deployment", {"template": {"metadata": {"labels": {"a": "b"}}, "spec": {}}})
    kept = k8s.usable_objects([make("Service", {"selector": "text"}), good, make("Pod", 3)])
    assert kept == [good]
    assert k8s.usable_objects([make("Widget", {"selector": "text", "template": "text"})])  # a custom kind may do this


def test_malformed_graph_entries_are_dropped_and_counted(capsys):
    node = {"file": "a.py", "type": "class"}
    query = sq.SemanticQuery.from_dict({"nodes": {"A": node, "B": 3, "C": {"file": []}},
                                        "edges": ["x", {"from": "A", "to": ["B"]}, {"from": "A", "to": "A"}]})
    assert list(query.graph["nodes"]) == ["A"] and len(query.graph["edges"]) == 1
    assert "ignored 4 malformed" in capsys.readouterr().err
    assert gb.from_graphify({"nodes": None, "links": None}) == {"nodes": {}, "edges": []} | {
        k: v for k, v in gb.from_graphify({"nodes": [], "links": []}).items() if k not in ("nodes", "edges")}


def test_a_go_file_with_a_broken_package_line_does_not_stop_the_index(tmp_path):
    (tmp_path / "a.go").write_text("package{}\nfunc F() {}\n")
    (tmp_path / "b.py").write_text("class Good: pass\n")
    assert "py:b" in gb.GraphBuilder(str(tmp_path)).build_graph()["nodes"]


def test_manifest_with_a_non_text_kind_is_skipped(tmp_path):
    (tmp_path / "a.yaml").write_text("apiVersion: v1\nkind: [x]\nmetadata: {name: a}\n")
    assert sg.load_k8s_desired([str(tmp_path)]) == {}


def test_malformed_terraform_module_index_is_ignored(tmp_path):
    index = tmp_path / ".terraform" / "modules" / "modules.json"
    index.parent.mkdir(parents=True)
    (tmp_path / "a.tf").write_text('module "x" { source = "./x" }\n')
    for text in ("[1]", '{"Modules": [1]}', '{"Modules": 1}'):
        index.write_text(text)
        assert "module:x" in gb.GraphBuilder(str(tmp_path)).build_graph()["nodes"]


def test_mcp_survives_bad_messages():
    server = mcp.CodeMapGraphifyMCP(graph={"nodes": {}, "edges": []})
    assert server.handle_rpc([1])["error"]["code"] == -32600
    code = """
import codemap_graphify_mcp as m
args = {"language": "python", "code": "(" * 200_000}
call = {"id": 1, "method": "tools/call", "params": {"name": "ast_dump_tree", "arguments": args}}
print(m.CodeMapGraphifyMCP(graph={}).handle_rpc(call)["error"])
"""
    out = subprocess.run([sys.executable, "-c", code], cwd=SCRIPTS, capture_output=True, text=True, timeout=60)
    assert "cannot handle" in out.stdout, out.stderr


@pytest.mark.parametrize("name,args", [
    ("aws_catalog.py", ["--region", "r"]), ("gcp_catalog.py", ["--project", "p"]),
])  # fmt: skip
def test_cloud_catalogs_report_bad_snapshots_without_a_traceback(tmp_path, name, args):
    (tmp_path / "i.json").write_text('{"vpcs": [{}]}' if name.startswith("aws") else "[3]")
    res = run_script(name, *args, "--input", tmp_path / "i.json")
    assert res.returncode == 2 and "Traceback" not in res.stderr


# --- secrets and text


def test_kubernetes_redaction_covers_arguments_and_connection_strings():
    clean = k8s.redact({"args": ["--db-password=hunter2zz", "--token", "hunter2zz", "--port", "80"],
                        "dsn": "postgres://u:hunter2zz@h/db", "note": "ghp_" + "a" * 36})  # fmt: skip
    assert "hunter2zz" not in json.dumps(clean) and "ghp_" not in json.dumps(clean)
    assert clean["args"][-2:] == ["--port", "80"]


def test_a_long_lower_case_secret_path_is_not_a_secret():
    path = "platform/production/payments/database/credentials"
    assert k8s.scan_for_secrets({"remoteKeys": [path]}) == []
    assert k8s.scan_for_secrets({"x": "Zq1" * 20})


def test_cloud_merge_refuses_a_base_graph_that_holds_a_secret(tmp_path):
    (tmp_path / "b.json").write_text('{"nodes": [{"id": "x", "password": "hunter2zz"}], "links": []}')
    (tmp_path / "i.json").write_text("{}")
    res = run_script("aws_catalog.py", "--region", "r", "--input", tmp_path / "i.json",
                     "--merge-with", tmp_path / "b.json", "--out", tmp_path / "o.json")  # fmt: skip
    assert res.returncode == 2 and not (tmp_path / "o.json").exists()


def test_iam_brackets_are_literal():
    arn = "arn:aws:secretsmanager:r:1:secret:a"
    snapshot = {"secrets": [{"Name": "a", "ARN": arn + "1"}], "inline_policies": [
        {"RoleArn": "arn:aws:iam::1:role/r", "PolicyName": "p",
         "Document": {"Statement": {"Effect": "Allow", "Resource": arn + "[0-9]"}}}]}  # fmt: skip
    assert not [e for e in aws.build_graphify(snapshot)["links"] if e["relation"] == "grants-access-to"]


def test_written_graphs_and_reports_hold_no_line_breaks_from_names(tmp_path):
    k8s.write_graph_atomic(tmp_path / "g.json", {"nodes": [{"id": "x\n## heading"}]})
    assert json.loads((tmp_path / "g.json").read_text())["nodes"][0]["id"] == "x ## heading"
    asset = {"name": "//x/projects/p/global/a", "assetType": "t", "displayName": "a\n## h"}
    (tmp_path / "i.json").write_text(json.dumps([asset]))
    res = run_script("gcp_catalog.py", "--project", "p", "--input", tmp_path / "i.json", "--format", "markdown")
    assert res.returncode == 0 and "\n## h" not in res.stdout


def test_registry_rejects_a_catalog_entry_with_an_invalid_name(tmp_path):
    store = reg.LocalStore(tmp_path)
    store.put("catalog/a.json", b'{"repo": "a\\n## heading"}')
    with pytest.raises(reg.StoreError):
        reg.load_catalog(store)


# --- files


def test_edit_keeps_line_endings_and_refuses_links(tmp_path):
    src = tmp_path / "A.java"
    src.write_bytes(b"class A {\r\n  int a() { return 1; }\r\n  int b() { return 2; }\r\n}\r\n")
    assert edit.semantic_replace(str(src), "method", "a", "int a() {\n return 3; }")
    assert src.read_bytes() == b"class A {\r\n  int a() {\r\n return 3; }\r\n  int b() { return 2; }\r\n}\r\n"
    link = tmp_path / "L.java"
    link.symlink_to(src)
    assert not edit.semantic_replace(str(link), "method", "a", "int a() { return 4; }")
    assert link.is_symlink() and b"return 4" not in src.read_bytes()


def test_reports_replace_a_link_at_the_output_path(tmp_path, monkeypatch):
    victim, repo = tmp_path / "victim", tmp_path / "r"
    victim.write_text("keep")
    repo.mkdir()
    (repo / "report.md").symlink_to(victim)
    (repo / "gog.json").symlink_to(victim)
    monkeypatch.setattr(sys, "argv", ["waa", str(repo), "--out", str(repo / "report.md")])
    waa.main()
    (tmp_path / "g.json").write_text('{"nodes": [], "links": []}')
    monkeypatch.setattr(sys, "argv", ["gog", "build", "--graph", f"a={tmp_path / 'g.json'}",
                                      "--out", str(repo / "gog.json")])  # fmt: skip
    gog.main()
    assert victim.read_text() == "keep"


def test_policy_text_does_not_choose_a_path(tmp_path):
    pols, src = tmp_path / "p", tmp_path / "r"
    pols.mkdir()
    src.mkdir()
    (src / "a.py").write_text("print(1)\n")
    for name, pid, rule in (("a", tmp_path / "escaped", "pattern: print($A)"), ("b", "bad", "nope: 1")):
        (pols / f"{name}.md").write_text(f"---\nid: {pid}\nlanguage: python\nrule:\n  {rule}\n---\n# t\n")
    waa.audit_directory(str(src), policies_dir=str(pols))
    assert not list(tmp_path.glob("escaped*"))


def test_noise_gate_counts_files_and_names_scripts_that_exist(tmp_path):
    repo = make_repo(tmp_path / "r")
    for i in range(3):
        (repo / f"a b c {i}.txt").write_text("needle\n")
    git(repo, "add", ".")
    assert noise_gate.count_hits(str(repo), "needle", "") == 3
    assert (noise_gate.SCRIPTS / "semantic_query.py").is_file()


# --- sources that crash the native parser


@pytest.mark.parametrize("name,text", [
    ("bad.py", "(" * 70_000), ("bad.py", "not " * 70_000), ("bad.java", "class A{" * 70_000),
    ("bad.go", "package a\nvar x = " + "*" * 70_000), ("bad.tf", "(" * 70_000),
])  # fmt: skip
@pytest.mark.parametrize("script,out", [("graph_builder.py", "--output"), ("code_mapper.py", "--out-dir")])
def test_one_file_that_crashes_the_parser_does_not_stop_the_index(tmp_path, name, text, script, out):
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / name).write_text(text)
    (repo / "good.py").write_text("class Good:\n    pass\n")
    res = run_script(script, repo, out, tmp_path / "out")
    assert res.returncode == 0, res.stderr[-500:]
    found = [p.read_text() for p in ([tmp_path / "out"] if out == "--output" else (tmp_path / "out").rglob("*.json"))]
    assert any("Good" in text or "py:good" in text for text in found)


def test_large_valid_sources_are_still_parsed():
    import safe_parse

    assert safe_parse.parse_is_safe("python", b"x = 1\n" * 50_000)
    assert not safe_parse.parse_is_safe("python", b"(" * 70_000)
    assert safe_parse.parse_is_safe("python", b"y = 2\n" * 50_000)  # a crash does not spoil the next file
