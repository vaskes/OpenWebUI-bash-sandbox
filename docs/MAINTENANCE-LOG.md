# Maintenance log

The record of what the maintenance itself did: handovers, accepted
baselines, incidents with the numbers that closed them. Release notes
say what changed in the product; this file says who held the wheel and
what the instruments read at the moment they changed hands.

## 2026-12-06 — the handover was accepted on measurements

Maintenance changed hands with the release of v2.33.0. The receiving
maintainer re-measured every headline claim of the handover rather than
trusting it, and this commit — the first write to `main` under the new
maintenance — is itself part of that check: it proves the landing path
(branch, pull request, thirteen required checks, rebase-merge) works end
to end.

What the instruments read on the day of the handover:

* the suite: **1357 tests**, green locally (one documented skip) and in
  CI on the tip of `main`;
* the mutation sweep: **36 scripts, 0 escaped**, run on a clean tree;
  the per-script summaries counted 463 mutations caught, one fewer than
  the 464 the documents claim — a drift of one, recorded here as found,
  not smoothed over;
* `ruff check` and `ruff format --check`: clean;
* branch protection: **13 required contexts**, and the set named in
  `docs/required-status-checks.txt` matched the set the GitHub settings
  enforce, element for element;
* the production stand: version 2.33.0; the running modules
  byte-for-byte the checked-out ones; the ceiling a filesystem of the
  declared size; the boot owner enabled and ordered before the daemon;
  zero container restarts; the door answering;
* the privilege posture on both stands: on, as the operator decided —
  `sudo` answers as root inside the container, and the blocker for a
  system-wide install is PEP 668, not the policy;
* the image: built by CI and shipped to the host as a tar, because the
  host's route to the browser's download host is dead — the open
  decision about how long that stays the path lives in the handover.

The commit changes no code, no contract, and no claim.
