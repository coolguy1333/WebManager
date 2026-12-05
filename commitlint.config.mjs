// Commit message rules, checked on every PR by .github/workflows/pr-title.yml.
// release-please reads these messages: fix: makes a patch release, feat: a
// minor one, feat!: a major one; the other types don't make a release.
export default {
  extends: ['@commitlint/config-conventional'],
  // Dependabot's action-pin bumps (.github/dependabot.yml) carry release notes with lines longer
  // than the 100-character body limit; their subject still follows the rules (ci(deps): ...).
  ignores: [(message) => /^Signed-off-by: dependabot\[bot\]/m.test(message)],
  rules: {
    'type-enum': [2, 'always', ['feat', 'fix', 'docs', 'chore', 'refactor', 'test', 'ci', 'perf', 'build']],
  },
};
