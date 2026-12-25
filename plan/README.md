# Plan Index

Status: index.

`plan/` records decisions, open work, and rationale. Code, tests, `docs/`,
and CI define current behavior. Read [operating-model.md](operating-model.md)
before adding, promoting, retiring, or refreshing anything here.

## Decisions In Force

- [roadmap/2026-08-03-peer-set-adr.md](roadmap/2026-08-03-peer-set-adr.md):
  every shipped transport and agent bridge stays in the tree, with twelve
  per-peer obligations and three revisit triggers.
- [roadmap/2026-12-25-voice-app-adr.md](roadmap/2026-12-25-voice-app-adr.md):
  `VoiceApp` is the one way to describe and run a bot. What a user learns, the
  package map, and what was removed.

## Open Work

- [roadmap/open-backlog.md](roadmap/open-backlog.md): the main queue, and the
  do-not-revive decisions.
- [roadmap/2026-09-05-next-level-developer-experience.md](roadmap/2026-09-05-next-level-developer-experience.md):
  the developer-experience slices DX1 to DX7.
- [peripherals/README.md](peripherals/README.md): separable follow-ups, each
  pinned to a source path.
- [peripherals/peripheral-deployment.md](peripherals/peripheral-deployment.md):
  the per-platform deployment tiers, runbooks, and rejection rationale that
  `docs/deployment/` does not carry yet.

## Archive

[archive/](archive/) holds completed and superseded plans, the 2026-07-26
critique, and the refactor metrics. Each file starts with a banner that names
what replaced it. Nothing routes work through this directory.

## Maintenance Rules

- Keep the root of `plan/` to this index and `operating-model.md`.
- Use [operating-model.md](operating-model.md) when adding, promoting,
  archiving, or refreshing a plan, and label every document with one of its
  status labels.
- Put new work in the narrowest existing backlog. Do not create a directory
  that would exist only to host its own index.
- Prefer adding a slice to an existing backlog over adding a file. A new file
  earns its place when it needs its own acceptance criteria.
- Retire by moving to `archive/` with a status banner naming the current
  source of truth. Do not delete, and do not silently rewrite old history —
  state the known drift instead.
