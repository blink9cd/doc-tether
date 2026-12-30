"""Grouped suite: the SL001-SL003 checks themselves, at the text level.

This tool's own findings, which shellcheck knows nothing about: an `exit` or a `set -<opts>`
in a script that runs in the operator's interactive shell, and the absence of an
executed-vs-sourced guard. All of it is pure text analysis -- comment stripping, heredoc and
paren awareness, command-position matching -- so these run without a subprocess. `_scan`
belongs here because only these classes drive a check off a synthesized body.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import shell_lint  # noqa: E402 - import follows the sys.path bootstrap above
from _fixtures import GUARD_LINE, MARKER_LINE  # noqa: E402 - beside this module, via the loader's top_level_dir


def _scan(body: str, *, guard: bool = True) -> list[str]:
    """Sourced-script finding codes for a MARKED script wrapping *body*.

    The executed-vs-sourced guard is included by default so SL003 does not mask
    the check under test; pass ``guard=False`` to exercise SL003 itself.
    """
    text = MARKER_LINE + (GUARD_LINE if guard else "") + body
    return [f.code for f in shell_lint.scan_sourced_script(Path("s.sh"), text)]


class TestSourcedMarker(unittest.TestCase):
    """The marker is a DECLARATION -- no marker, no checks."""

    def test_bare_marker(self) -> None:
        self.assertTrue(shell_lint.is_sourced_marker("# sourced-script"))

    def test_indented_and_trailing_whitespace(self) -> None:
        self.assertTrue(shell_lint.is_sourced_marker("   # sourced-script  "))

    def test_labeled_marker(self) -> None:
        self.assertTrue(shell_lint.is_sourced_marker("# sourced-script: venv setup"))

    def test_prose_mentioning_sourcing_is_not_a_marker(self) -> None:
        self.assertFalse(shell_lint.is_sourced_marker("# source this, do not run it"))

    def test_marker_prefix_without_the_separator_is_not_a_marker(self) -> None:
        self.assertFalse(shell_lint.is_sourced_marker("# sourced-scripts plural"))

    def test_find_returns_the_marker_line_number(self) -> None:
        self.assertEqual(
            shell_lint.find_sourced_marker("#!/bin/bash\n# sourced-script\necho hi\n"),
            2,
        )

    def test_find_returns_none_when_absent(self) -> None:
        self.assertIsNone(shell_lint.find_sourced_marker("echo hi\n"))


class TestStripComment(unittest.TestCase):
    """Comment stripping is load-bearing, not polish.

    Real sourced scripts DOCUMENT the hazards in prose ("never
    exit", "deliberately NO set -euo pipefail"), so a matcher that reads comments
    reports the disclaimers as the violations they disclaim.
    """

    def test_full_line_comment(self) -> None:
        self.assertEqual(shell_lint.strip_comment("# exit 1"), "")

    def test_trailing_comment(self) -> None:
        self.assertEqual(shell_lint.strip_comment("echo hi  # exit 1"), "echo hi  ")

    def test_hash_in_single_quotes(self) -> None:
        line = "printf 'a # b'"
        self.assertEqual(shell_lint.strip_comment(line), line)

    def test_hash_in_double_quotes(self) -> None:
        line = 'printf "a # b"'
        self.assertEqual(shell_lint.strip_comment(line), line)

    def test_parameter_count_is_not_a_comment(self) -> None:
        line = 'if [ "$#" -gt 0 ]; then'
        self.assertEqual(shell_lint.strip_comment(line), line)

    def test_array_length_is_not_a_comment(self) -> None:
        line = "n=${#arr[@]}"
        self.assertEqual(shell_lint.strip_comment(line), line)

    def test_hash_mid_word_is_not_a_comment(self) -> None:
        line = "foo=bar#baz"
        self.assertEqual(shell_lint.strip_comment(line), line)

    def test_escaped_hash_is_not_a_comment(self) -> None:
        line = "echo \\# not a comment"
        self.assertEqual(shell_lint.strip_comment(line), line)

    def test_single_quote_inside_double_quotes_does_not_toggle(self) -> None:
        line = 'printf "it\'s # fine"'
        self.assertEqual(shell_lint.strip_comment(line), line)

    def test_double_quote_inside_single_quotes_does_not_toggle(self) -> None:
        line = "printf 'say \"hi\" # fine'"
        self.assertEqual(shell_lint.strip_comment(line), line)

    def test_backslash_is_literal_inside_single_quotes(self) -> None:
        """A trailing \\ does not escape the closing quote, so the # IS a comment."""
        self.assertEqual(
            shell_lint.strip_comment("printf 'a\\' # real comment"), "printf 'a\\' "
        )


class TestIterCodeLines(unittest.TestCase):
    """Code lines drop comments and skip heredoc BODIES.

    A shell ``usage()`` heredoc
    naturally contains the word "exit" in its help prose.
    """

    def test_comments_stripped_but_line_numbers_preserved(self) -> None:
        pairs = list(shell_lint.iter_code_lines("echo a\n# exit 1\necho b\n"))
        self.assertEqual([n for n, _ in pairs], [1, 2, 3])
        self.assertEqual(pairs[1][1], "")

    def test_heredoc_body_is_skipped(self) -> None:
        text = "cat <<EOF\nexit 1\nEOF\necho after\n"
        self.assertEqual([n for n, _ in shell_lint.iter_code_lines(text)], [1, 4])

    def test_dash_heredoc_with_indented_delimiter(self) -> None:
        text = "cat <<-EOF\n\texit 1\n\tEOF\necho after\n"
        self.assertEqual([n for n, _ in shell_lint.iter_code_lines(text)], [1, 4])

    def test_quoted_heredoc_delimiter(self) -> None:
        text = "cat <<'EOF'\nexit 1\nEOF\necho after\n"
        self.assertEqual([n for n, _ in shell_lint.iter_code_lines(text)], [1, 4])

    def test_unterminated_heredoc_skips_the_remainder(self) -> None:
        """Conservative by design: under-report rather than read a body as code."""
        self.assertEqual(
            [n for n, _ in shell_lint.iter_code_lines("cat <<EOF\nexit 1\n")], [1]
        )

    def test_heredoc_in_a_usage_function_hides_its_help_prose(self) -> None:
        text = "usage() {\n  cat <<EOF\n  --help   exit after printing\nEOF\n}\n"
        self.assertEqual(_scan(text), [])

    def test_here_string_does_not_open_heredoc(self) -> None:
        """Bash here-strings (<<<) must not swallow the rest of the file."""
        text = "read -r val <<<foo\nexit 1\nset -e\n"
        self.assertEqual([n for n, _ in shell_lint.iter_code_lines(text)], [1, 2, 3])
        self.assertEqual(_scan(text, guard=False), ["SL001", "SL002", "SL003"])


class TestExitCheck(unittest.TestCase):
    """SL001: an ``exit`` in a sourced script terminates the CALLER's shell."""

    def test_top_level_exit(self) -> None:
        self.assertEqual(_scan("exit 1\n"), ["SL001"])

    def test_indented_exit_inside_a_function(self) -> None:
        self.assertEqual(_scan("f() {\n    exit 1\n}\n"), ["SL001"])

    def test_exit_after_or_operator(self) -> None:
        self.assertEqual(_scan("cmd || exit 1\n"), ["SL001"])

    def test_exit_after_semicolon(self) -> None:
        self.assertEqual(_scan("cmd; exit 1\n"), ["SL001"])

    def test_exit_after_then_keyword(self) -> None:
        self.assertEqual(_scan("if cmd; then exit 1; fi\n"), ["SL001"])

    def test_exit_in_a_comment_is_not_a_finding(self) -> None:
        """The real subject's header says "never exit" -- prose, not code."""
        self.assertEqual(_scan("# handled with return, never exit\n"), [])

    def test_exit_in_a_same_line_subshell_is_not_a_finding(self) -> None:
        self.assertEqual(_scan("( cmd || exit 1 )\n"), [])

    def test_exit_in_command_substitution_is_not_a_finding(self) -> None:
        self.assertEqual(_scan("v=$( cmd || exit 1 )\n"), [])

    def test_exit_prefixed_identifier_is_not_a_finding(self) -> None:
        self.assertEqual(_scan("exit_code=1\n"), [])

    def test_case_arm_close_paren_does_not_suppress_a_later_exit(self) -> None:
        """A case arm's ) has no opening ( -- depth must floor at 0, not go negative."""
        self.assertEqual(_scan("case $1 in\n  a) exit 1 ;;\nesac\n"), ["SL001"])

    def test_column_points_at_the_exit_token(self) -> None:
        text = MARKER_LINE + GUARD_LINE + "cmd || exit 1\n"
        findings = shell_lint.scan_sourced_script(Path("s.sh"), text)
        self.assertEqual([(f.line, f.column) for f in findings], [(3, 8)])

    def test_many_exit_calls_on_one_line_stay_linear(self) -> None:
        """_find_command_uses must scan paren depth incrementally in O(N)."""
        line = ";exit" * 4000
        start = time.perf_counter()
        findings = shell_lint.check_exit_calls(Path("s.sh"), [(1, line)])
        elapsed = time.perf_counter() - start
        self.assertEqual(len(findings), 4000)
        self.assertLess(elapsed, 0.5)


class TestShellOptionsCheck(unittest.TestCase):
    """SL002: shell options are global and outlive the function that set them."""

    def test_set_e(self) -> None:
        self.assertEqual(_scan("set -e\n"), ["SL002"])

    def test_set_euo_pipefail(self) -> None:
        self.assertEqual(_scan("set -euo pipefail\n"), ["SL002"])

    def test_set_o_pipefail(self) -> None:
        self.assertEqual(_scan("set -o pipefail\n"), ["SL002"])

    def test_set_x_also_leaks_to_the_caller(self) -> None:
        """xtrace left on turns the operator's own prompt into a trace log."""
        self.assertEqual(_scan("set -x\n"), ["SL002"])

    def test_positional_reset_is_not_an_option(self) -> None:
        self.assertEqual(_scan('set -- "$@"\n'), [])

    def test_restoring_form_is_out_of_scope(self) -> None:
        self.assertEqual(_scan("set +e\n"), [])

    def test_set_in_a_comment_is_not_a_finding(self) -> None:
        """The real subject's header says "deliberately NO set -euo pipefail"."""
        self.assertEqual(_scan("# deliberately NO set -euo pipefail here\n"), [])

    def test_set_inside_a_subshell_is_not_a_finding(self) -> None:
        self.assertEqual(_scan("( set -e; cmd )\n"), [])

    def test_bare_set_is_not_a_finding(self) -> None:
        self.assertEqual(_scan("set\n"), [])


class TestSourcedGuardCheck(unittest.TestCase):
    """SL003: without a guard, a user who RUNS the script gets no warning."""

    def test_missing_guard(self) -> None:
        self.assertEqual(_scan("echo hi\n", guard=False), ["SL003"])

    def test_bash_source_compared_to_dollar_zero(self) -> None:
        self.assertEqual(_scan("echo hi\n"), [])

    def test_reversed_comparison_order(self) -> None:
        body = 'if [ "$0" = "${BASH_SOURCE[0]}" ]; then :; fi\n'
        self.assertEqual(_scan(body, guard=False), [])

    def test_zsh_eval_context(self) -> None:
        body = "case $ZSH_EVAL_CONTEXT in *:file) : ;; esac\n"
        self.assertEqual(_scan(body, guard=False), [])

    def test_return_probe_idiom(self) -> None:
        body = "(return 0 2>/dev/null) || printf warn\n"
        self.assertEqual(_scan(body, guard=False), [])

    def test_zsh_script_name_expansion(self) -> None:
        body = "me=${(%):-%x}\n"
        self.assertEqual(_scan(body, guard=False), [])

    def test_form_feed_and_line_separator_do_not_shift_line_numbers(self) -> None:
        text = "#!/bin/bash\n# a\x0cb\u2028c\n# sourced-script\nexit 1\n"
        findings = shell_lint.scan_sourced_script(Path("s.sh"), text)
        self.assertEqual(
            [(f.line, f.code) for f in findings], [(4, "SL001"), (3, "SL003")]
        )

    def test_bash_source_alone_is_not_a_guard(self) -> None:
        """dirname "${BASH_SOURCE[0]}" is location-independence, not a guard.

        Most BASH_SOURCE uses are exactly that, in executed scripts:
        which is why the guard must be the COMPARISON, never the bare name.
        """
        body = 'D="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"\n'
        self.assertEqual(_scan(body, guard=False), ["SL003"])

    def test_a_commented_out_guard_is_not_a_guard(self) -> None:
        body = '# if [ "${BASH_SOURCE[0]}" = "$0" ]; then :; fi\n'
        self.assertEqual(_scan(body, guard=False), ["SL003"])

    def test_finding_anchors_at_the_marker_line(self) -> None:
        text = "#!/bin/bash\n# sourced-script\necho hi\n"
        findings = shell_lint.scan_sourced_script(Path("s.sh"), text)
        self.assertEqual(
            [(f.line, f.column, f.code) for f in findings], [(2, 1, "SL003")]
        )

    def test_quoted_and_escaped_heredoc_or_paren_cannot_suppress_checks(self) -> None:
        for body in (
            'echo "<<EOF"\nexit 1\n',
            "echo '<<EOF'\nexit 1\n",
            "echo \\<<EOF\nexit 1\n",
            'echo "("; exit 1\n',
            "echo '('; exit 1\n",
            "echo \\(; exit 1\n",
            'echo "$(exit 1)"; exit 1\n',
            'x="$((1 + 2))"; exit 1\n',
            'echo "$( (true) )"; exit 1\n',
            "echo `echo hi`; exit 1\n",
            'echo "a\'b"; exit 1\n',
        ):
            with self.subTest(body=body):
                self.assertEqual(_scan(body), ["SL001"])
        self.assertEqual(_scan('echo "; exit 1"\n'), [])
        self.assertEqual(_scan("echo 'a'; (exit 1)\n"), [])
        self.assertEqual(_scan('echo "$(set -e)"\n'), [])
