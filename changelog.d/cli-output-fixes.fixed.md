- **`lager gpo NET LEVEL --hold --json` prints one JSON object.** The note
  that `--hold` has no effect now goes to stderr, so it does not follow the
  JSON object on stdout.
- `lager python` and `lager drivers install` leave a Python virtual env out of the upload when the command runs from outside the project directory or the env sits in a subdirectory. Before, the env was zipped and sent to the box unless it was at the top of a project run from that same directory. A folder whose name only starts with a venv's name, such as `venvdata/`, is no longer left out with it.
- A `%` in a `.lager` value, such as a devenv command saved with `lager devenv add stamp 'date +%s'`, no longer makes `lager debug` stop with a traceback when it reads the project `.lager`. Values are now read literally, so `%%` and `%(name)s` also come back unchanged.
- `lager wifi delete-connection` exits 7 when the confirmation prompt is answered "no", as other confirmations do, instead of exiting 0.
- `lager wifi connect` and `delete-connection` count the SSID length in UTF-8 bytes, so an SSID over the 32-byte 802.11 limit is refused even when it has 32 or fewer characters.
- `lager usb --json NET COMMAND` and `lager usb NET --json COMMAND` print JSON. The group's `--json` was ignored, and after the net name it failed with "No such command '--json'".
- `lager boxes add` and `lager boxes edit` refuse an address with a newline inside it, such as `box\n.example.com`. The hostname check accepted a label that ended in a newline.
