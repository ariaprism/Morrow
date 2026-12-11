# Contributing

Thank you for helping improve Morrow.

1. Keep changes focused and preserve the "behind the wall" product principle: model, tool, memory, and provider details should not leak into ordinary chat bubbles.
2. Do not commit personal conversations, databases, uploads, API keys, access tokens, hostnames, or backups.
3. Add or update regression tests for behavior changes.
4. Run `python -m compileall -q -x '(^|[\\/])(?:\.venv|venv|node_modules|data)([\\/]|$)' .` and `python -m unittest discover -s tests -p "test_*.py"` before opening a pull request.
5. Explain user-visible changes and any migration or privacy impact in the pull request.

By contributing, you agree that your contribution is licensed under the MIT License.

## Deployment changes

`Deploy Morrow` is a manual workflow for the private Linux test instance. Keep connection information in the `test-server` GitHub Environment, never in tracked files. Deployment boundary tests are in `tests/test_deployment.py`; the rollback test also runs on Linux in CI. Changes to the receiver must be tested before updating its root-owned server installation. See `docs/deployment.zh-CN.md` for the release layout and setup. The public demo has its own deployment workflow.

Maintenance regression coverage is in `tests/test_maintenance.py` and `tests/maintenance.test.mjs`. Mock GitHub, public health probes and push delivery; never use a real deployment token in tests. Health/update runtime records must stay out of portable backups.
