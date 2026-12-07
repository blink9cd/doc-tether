"""The fixtures shell_lint's grouped suites are built on.

Shared by composition -- imported, never subclassed. They live here rather than
inside one suite because a fixture imported ACROSS suites is what makes the
decomposition honest: the alternative is near-copies that drift, and a drifted copy
fails in whichever suite touches it first, pointing at the wrong subject.

Every helper is PUBLIC. A leading underscore would claim these are private to one
module, which stopped being true the moment a second suite imported them.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


MARKER_LINE = "# sourced-script\n"


GUARD_LINE = 'if [ "${BASH_SOURCE[0]}" = "$0" ]; then printf warn; fi\n'
