# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue.

1. On this repository's **Security** tab, open **Advisories** and choose
   **Report a vulnerability**.
2. Say what the problem is, how to reproduce it, which version or commit
   you tested, and what someone could do with it.

GitHub keeps the report private between you and the maintainer, and the fix
is worked out there before anything is made public. If you don't see
**Report a vulnerability**, open an issue that asks for a private way to
send a report, without any details of the problem.

Test only against a copy of the connector you run yourself, with a Canvas
you are allowed to test in. Don't test against a school's live Canvas or a
connector that serves real courses, and don't open, change or keep other
people's data.

## Supported versions

Security fixes go into the latest release. Check
[CHANGELOG.md](CHANGELOG.md) and update before you report, in case the
problem is already fixed.

## What this policy covers

This repository's code: the LTI launch and registration, how Canvas API
tokens are stored and used, the course, review and admin pages, the Files
overlay (`panorama.js`) and the theme file, and how one campus's data is
kept apart from another's.

Report these elsewhere:

- **Equalify Iris**, including the public Iris at UIC: the
  [Equalify Iris project](https://github.com/EqualifyEverything/equalify-iris).
- **Canvas**: Instructure.
- **A school's own server, proxy or settings**: that school.

## Running your copy safely

- Keep `.env` and `keys/` private, and change a secret as soon as it may
  have leaked ([docs/OPERATIONS.md](docs/OPERATIONS.md#secrets)).
- Serve the connector only over HTTPS.
- With the public Iris, keep the privacy check on: anyone who can reach that
  Iris can read what it converted.
- Give an Iris of your own a token, and keep it off the public internet.
