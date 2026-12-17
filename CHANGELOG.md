# Changelog

## 0.3.0

- Initial standalone release extracted from `oh-my-harness`.
- Split into `python-repl-core`, `python-repl`, `adapters/agy`, and `adapters/pi`.
- Replaced hardcoded personal CLI guards with config-driven `guards.json` policy rules.
- Upgraded vendored Prime RLM kernel to `v0.10.8` (`821925f705`) and added `rlm.file_guard` / `boot_arm_persisted_runs` shims.
