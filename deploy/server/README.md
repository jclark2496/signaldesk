# deploy/server — review-only mirrors of server-side scripts

This directory holds byte-identical copies of root-owned scripts that run on
VPS2 but are not otherwise tracked in this repository. They exist so the
server-side logic is auditable in version control. **These files are not
executed or installed from the repo** — the canonical copies live on the
server and are owned by root.

## signaldesk-publish-page

- **Canonical location:** `/usr/local/sbin/signaldesk-publish-page` on VPS2,
  installed and owned by `root:root`.
- **Invoked by:** `signaldesk-deploy`, via sudo, with **no arguments**. The
  built page is piped to it on stdin; it never reads a path from the caller.
- **sudoers entry:** one rule that lets the deploy user run only this wrapper,
  with no arguments. The exact line is kept on the server, not in this repository.
- **What it does:** holds `/opt/signal.sandalsrocks.com/refresh.lock`
  (`flock -w 900`) for the whole publish, embeds the live feed/pattern stats
  the same way the refresh does, fails closed unless the page's stripped
  sha256 is unchanged by the embed, then swaps the page in with a single
  `root:root` 664 rename. It restarts nothing.
- **Hash pin:** `906c044f7638182b12db2ec4e5ba8ced4c147ef0bcf718e08bda14034347fa40`
  (3526 bytes), verified on VPS2 by Hermes on 2026-10-05.
- **Verify this mirror matches the pin:**
  ```
  sha256sum -c signaldesk-publish-page.sha256
  ```

Whenever the live wrapper changes, update this mirror and the pin together.

## Known follow-up (not addressed here)

The gateway workflow still carries 14 `sudo install … publish-stage/…` lines
with symlink exposure. That is tracked as a separate follow-up.
