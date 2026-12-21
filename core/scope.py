"""Guard legacy recursive grants with the same live identities and write scopes."""

import sys

from . import report, settings


def allowed(ct, dst, uid):
    view = report.inspect(ct, settings.load(), False)
    if view["lock"] or view["pending"] or not view["pid"]:
        return False
    return any(
        row["path"] == dst and row["uid"] == uid and row["action"] in ("ok", "grant")
        for row in view["permissions"]
    )


if __name__ == "__main__":
    sys.exit(0 if allowed(sys.argv[1], sys.argv[2], int(sys.argv[3])) else 1)
