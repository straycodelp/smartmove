Target: <!-- patch, minor, or no release -->

## Changes

## Test plan

- [ ] A change of behaviour changes docs/SPEC.md first; tests name their rules
- [ ] A bug fix starts with a failing test
- [ ] Whole suite unprivileged and as root (`make test`)
- [ ] Mutation testing on the changed functions: no unexplained survivors
- [ ] CHANGELOG under `[Unreleased]`, if users notice the change
