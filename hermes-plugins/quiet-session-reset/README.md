# quiet-session-reset

Suppresses random reset tips by replacing `hermes_cli.tips.get_random_tip` with a function that raises `RuntimeError`. This relies on Hermes callers catching that exception; compatibility depends on the installed Hermes version. It affects all callers in the gateway process, not just one chat. Test in an isolated installation before enabling.

## Prerequisites and installation

Requires a Hermes gateway with Python 3 and the `hermes_cli.tips` module. Copy this directory to your Hermes home `plugins/` directory, enable the plugin using your Hermes installation's plugin management, and restart the gateway if required. No configuration or network access is required. Disable the plugin and restart the gateway to restore the original behavior.

## Tests

Run `python -m unittest discover -s . -p 'test*.py' -v` from this directory. The hook test uses a mock Hermes module; it does not establish compatibility with your installed gateway.

## Changelog

- 1.3.1: Initial public release of the existing reset-tip suppression plugin.
