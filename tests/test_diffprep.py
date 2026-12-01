from mrstat.diffprep import CleanOptions, category, clean, facts_line, is_comment, is_import

BLOCK = ["def compute_total(items):", "    subtotal = sum(i.price for i in items)",
         "    tax_amount = subtotal * TAX_RATE", "    return subtotal + tax_amount"]


def d(*hunks):
    return "\n".join(hunks) + "\n"


def test_whitespace_only_changes_disappear():
    diff = d("@@ -1,3 +1,3 @@ def f():", " a = 1", "-    x = compute( 1,2 )", "+    x = compute(1, 2)",
             "+", " b = 2")
    f = clean([("m.py", "modified", diff)], CleanOptions())[0]
    assert f.hunks == [] and f.facts.whitespace == 3 and (f.facts.added, f.facts.deleted) == (0, 0)


def test_moved_block_across_files_becomes_marker():
    old = d("@@ -10,6 +10,2 @@ class A:", " keep_me = True", *[f"-{l}" for l in BLOCK], " other = 1")
    new = d("@@ -1,0 +1,5 @@", *[f"+    {l}" for l in BLOCK], "+NEW_CONSTANT = 3")  # re-indented
    a, b = clean([("a.py", "modified", old), ("b.py", "added", new)], CleanOptions())
    assert "~ [4 lines moved to b.py]" in a.render() and "subtotal" not in a.render()
    assert "~ [4 lines moved from a.py]" in b.render() and "+NEW_CONSTANT = 3" in b.render()
    assert a.facts.moved == 4 and b.facts.moved == 4 and b.facts.added == 1


def test_short_common_lines_are_not_moves():
    old = d("@@ -1,3 +1,0 @@", "-}", "-return x;", "-}")
    new = d("@@ -1,0 +1,3 @@", "+}", "+return x;", "+}")
    a, b = clean([("a.java", "modified", old), ("b.java", "modified", new)], CleanOptions())
    assert a.facts.moved == 0 and a.facts.deleted == 3


def test_comments_imports_and_context():
    diff = d("@@ -1,9 +1,10 @@ void run()", " ctx1", " ctx2", " ctx3", "+import java.util.List;",
             "+// explain the loop", "+for (int i = 0; i < n; i++) total += i;", "+*ptr = 5;",
             " ctx4", " ctx5", " ctx6")
    f = clean([("src/Run.java", "modified", diff)], CleanOptions(context_lines=1))[0]
    text = f.render()
    assert "import" not in text and "explain" not in text and "*ptr = 5;" in text
    assert " ctx3" in text and " ctx4" in text and " ctx1" not in text and " ctx6" not in text
    assert (f.facts.imports, f.facts.comments, f.facts.added) == (1, 1, 2)
    assert text.startswith("@@ void run()")
    assert "in: void run()" in facts_line(f.facts)


def test_categories_and_language_rules():
    assert category("src/main/java/A.java") == "code"
    assert category("src/test/java/ATest.java") == "test"
    assert category("tests/test_x.py") == "test"
    assert category("src/FooTests.cs") == "test" and category("lib/foo.spec.ts") == "test"
    assert category("mrstat/selftest.py") == "code" and category("src/contest.py") == "code"
    assert category("docs/guide.md") == "docs" and category(".gitlab-ci.yml") == "config"
    assert is_comment("# note", "python") and not is_comment("# not a comment", "c")
    assert is_import("#include <vector>", "cpp") and is_import("from a import b", "python")
    assert not is_import("important = 1", "python")


def test_identifier_rename_across_files_becomes_marker():
    a = d("@@ -1,4 +1,4 @@ class Orders:",
          "-    total = calcSum(items)", "-    log(calcSum(extra))",
          "+    total = computeSum(items)", "+    log(computeSum(extra))",
          " done = True",
          "-    if limit < 3: x = 1", "+    if limit <= 3: x = 1")  # real change, not a rename
    b = d("@@ -5,2 +5,3 @@ def report():", "-    r = calcSum(rows)", "+    r = computeSum(rows)",
          "+    print(r)",
          "-    flag = true", "+    flag = false")  # literal change, never a rename
    fa, fb = clean([("a.py", "modified", a), ("b.py", "modified", b)], CleanOptions())
    assert "~ [2 line pairs only rename: calcSum -> computeSum]" in fa.render()
    assert "calcSum(items)" not in fa.render() and "+    if limit <= 3: x = 1" in fa.render()
    assert "~ [1 line pair only rename: calcSum -> computeSum]" in fb.render()
    assert "+    print(r)" in fb.render() and "+    flag = false" in fb.render()
    assert (fa.facts.renamed, fb.facts.renamed) == (4, 2)
    assert fa.facts.rename_subs[("calcSum", "computeSum")] == 2
    assert "renamed" in facts_line(fa.facts)


def test_rare_substitution_is_not_a_rename():
    diff = d("@@ -1,2 +1,2 @@", "-    a = getFirst(x)", "-    b = getFirst(y)",
             "+    a = getLast(x)", "+    b = getLast(y)")  # only 2 pairs < min_rename_lines=3
    f = clean([("m.py", "modified", diff)], CleanOptions())[0]
    assert f.facts.renamed == 0 and "+    a = getLast(x)" in f.render()
    f = clean([("m.py", "modified", diff)], CleanOptions(min_rename_lines=2))[0]
    assert f.facts.renamed == 4


def test_applied_heuristics_only_lists_what_changed_input():
    from mrstat.diffprep import HEURISTICS, applied_heuristics

    diff = d("@@ -1,5 +1,5 @@", " a = 1", " b = 2", " c = 3", "-x = 1", "+x = 2", " d = 4")
    f = clean([("m.py", "modified", diff)], CleanOptions())[0]
    assert applied_heuristics([f.facts]) == {"context": HEURISTICS["context"]}
    diff = d("@@ -1,2 +1,2 @@", "-x = 1", "+x  =  1", "-y = 1", "+y = 2")
    f = clean([("m.py", "modified", diff)], CleanOptions())[0]
    assert applied_heuristics([f.facts], excluded=True) == {"exclude": 1, "whitespace": 1}
