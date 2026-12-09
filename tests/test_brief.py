"""Unit tests for the brief builder.

The brief builder is a pure helper, so these tests call it directly (the
spec exempts pure helpers from the CLI seam). The fixture tree:

    repo/
      README.md            100 lines
      pkg/
        __init__.py        empty
        mod.py             10 lines
        deep/a/b/file.py   1 line (path depth 5, past the tree cap)
      docs/notes.rst       5 lines
      web/app.js           30 lines
      node_modules/dep.js  100 lines (excluded)
      .git/config          1 line (excluded)
"""

import re

import council


def _full_tree(tmp_path):
    repo = tmp_path / "repo"
    (repo / "pkg" / "deep" / "a" / "b").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("")
    (repo / "pkg" / "mod.py").write_text("VALUE = 1\n" * 10)
    (repo / "pkg" / "deep" / "a" / "b" / "file.py").write_text("x = 1\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "notes.rst").write_text("Notes\n" * 5)
    (repo / "web").mkdir()
    (repo / "web" / "app.js").write_text("var x = 1;\n" * 30)
    (repo / "README.md").write_text("\n".join("line %d" % i for i in range(100)) + "\n")
    nm = repo / "node_modules"
    nm.mkdir()
    (nm / "dep.js").write_text("var dep = 1;\n" * 100)
    dotgit = repo / ".git"
    dotgit.mkdir()
    (dotgit / "config").write_text("[core]\n")
    return repo


def test_brief_is_deterministic(tmp_path):
    target = _full_tree(tmp_path)

    assert council.build_brief(target) == council.build_brief(target)


def test_totals_and_size_cap_result(tmp_path):
    brief = council.build_brief(_full_tree(tmp_path))

    # 6 text files counted (README included); node_modules and .git excluded.
    # Lines: README 100 + mod.py 10 + file.py 1 + notes.rst 5 + app.js 30.
    assert "Files: 6 text files, 146 lines" in brief
    assert "within cap" in brief


def test_tree_is_depth_limited(tmp_path):
    brief = council.build_brief(_full_tree(tmp_path))
    tree = brief.split("## Directory tree (depth 3)\n")[1].split("\n\n")[0]

    assert "pkg/" in tree
    assert "  mod.py" in tree           # depth 2, shown
    assert "    a/" in tree             # depth 3, shown
    assert "      ..." in tree          # omission marker where depth 4 would be
    assert "file.py" not in tree        # depth 5, omitted from the tree
    assert "\n      b/" not in "\n" + tree  # depth 4 dir omitted (web/ is fine)
    # The deepest file still shows up in the largest-files section.
    assert "deep/a/b/file.py" in brief


def test_tree_excludes_excluded_directories(tmp_path):
    brief = council.build_brief(_full_tree(tmp_path))

    assert "node_modules" not in brief
    assert "dep.js" not in brief
    assert ".git" not in brief


def test_language_histogram_counts_lines(tmp_path):
    brief = council.build_brief(_full_tree(tmp_path))

    assert "  js: 30 lines across 1 file" in brief
    assert "  py: 11 lines across 3 files" in brief
    assert "  rst: 5 lines across 1 file" in brief
    # Sorted by line count, descending.
    positions = [brief.index("  js:"), brief.index("  py:"), brief.index("  rst:")]
    assert positions == sorted(positions)


def test_largest_files_capped_at_twenty(tmp_path):
    target = tmp_path / "repo"
    target.mkdir()
    for i in range(25):
        (target / ("f%02d.txt" % i)).write_text("x" * (i * 10))

    brief = council.build_brief(target)
    section = brief.split("## Largest files\n")[1].split("\n\n")[0]
    entries = [line for line in section.splitlines() if line.strip()]

    assert len(entries) == 20
    assert "f24.txt (240 bytes)" in section
    assert "f05.txt (50 bytes)" in section
    assert "f00.txt" not in section  # the five smallest dropped
    sizes = [int(re.search(r"\((\d+) bytes\)", e).group(1)) for e in entries]
    assert sizes == sorted(sizes, reverse=True)


def test_readme_head_is_capped(tmp_path):
    brief = council.build_brief(_full_tree(tmp_path))

    assert "## README (first 80 lines)" in brief
    assert "line 0" in brief
    assert "line 79" in brief
    assert "line 80" not in brief


def test_binary_and_symlinked_files_are_excluded(tmp_path):
    target = tmp_path / "repo"
    target.mkdir()
    (target / "binary.py").write_bytes(b"\x00\x01\x02not text\n")
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 1\n")
    (target / "link.py").symlink_to(outside)
    (target / "ok.py").write_text("VALUE = 1\n")

    brief = council.build_brief(target)

    assert "binary.py" not in brief
    assert "link.py" not in brief
    assert "ok.py" in brief
    assert "Files: 1 text files" in brief


def test_empty_target_renders_placeholder_sections(tmp_path):
    target = tmp_path / "empty"
    target.mkdir()

    brief = council.build_brief(target)

    assert "Files: 0 text files, 0 lines" in brief
    assert "## Directory tree (depth 3)\n(empty)" in brief
    assert "## Languages\n(none)" in brief
    assert "## Largest files\n(none)" in brief
    assert "## README" not in brief


def test_brief_is_capped_near_four_thousand_tokens(tmp_path):
    target = tmp_path / "repo"
    target.mkdir()
    for i in range(900):
        (target / ("module_number_%04d.py" % i)).write_text("x = %d\n" % i * 20)

    brief = council.build_brief(target)

    assert len(brief) <= council.BRIEF_MAX_CHARS
    assert council.TRUNCATION_MARKER in brief