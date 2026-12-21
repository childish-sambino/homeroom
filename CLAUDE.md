# homeroom

Run the tests with `.venv/bin/python -m unittest discover -s tests`. Set up the venv as the README's Setup section says. The tests need no Playwright, network, Keychain, or browser, so keep it that way.

Playwright is imported lazily, inside the functions that launch a browser (`Live._once` and `login` in `homeroom/xbox.py`). Don't add a top-level `playwright` import: `import homeroom.xbox` and the test suite must work without it installed.

This repo is public. Never put a real name, email address, Duolingo user id, Microsoft puid, Keychain value, or local path in anything committed, including tests, examples, docs, and the skill. Use synthetic names (Ann, Ben, Cy; fixer Pat) and `example.com` addresses. The real config, state, history, logs, and Chrome profile live only in the gitignored `data/` folder.

`jobs.toml` ids (`duolingo`, `xbox`) are what `homeroom/paths.py` looks up with lookout's `manifest.job`, so rename them in both places. The Keychain item names (`duolingo-token-<key>`, `gmail-app-password`) and the state file formats are stored on users' machines, so don't change them.

The dashboard page is one file, `homeroom/dashboard.html`, with its CSS and JS inline and no external assets, and the server has GET routes only. Keep both true. The page's address on any published domain never goes in this repo, including jobs.toml `links`.
