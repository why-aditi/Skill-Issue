# CLAUDE.md

## Commit authorship (Keshav's sessions)

When an AI assistant commits on behalf of Keshav (GitHub `keshav1441`):

- Author and committer are `keshav1441 <152769501+keshav1441@users.noreply.github.com>`. Set it in the checkout before the first commit:
  `git config user.name keshav1441 && git config user.email 152769501+keshav1441@users.noreply.github.com`
- Never commit as an assistant identity (`Claude <noreply@anthropic.com>`, `Keshav <keshav@aiassistant.co>` or similar).
- No `Co-Authored-By: Claude ...` or `Claude-Session: ...` trailers in commit messages.
- Use the no-reply address above, never a personal email.
