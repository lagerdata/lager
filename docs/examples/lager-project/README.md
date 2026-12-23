# Example Lager project

A small product repository laid out the way Lager expects, for
[Setting Up a Project Repository](https://docs.lagerdata.com/source/getting-started/setting-up-a-project-repo).
Copy it to the top of your own repository and replace the parts.

```
lager.yaml                     the registry: what each bench UID and DUT UID stands for
benches/motor-bench/           one bench type
  bench.yaml                   its nets (`lager nets apply` reads it)
  README.md                    how the bench works and its safety rules
  schematic/                   the bench's design files
  scripts/                     debug scripts that bench.yaml names
hardware/board-x/              one board type: its hardware project
firmware/                      the firmware, as you keep it now
```

The revisions in `lager.yaml` are placeholders. After you commit the bench and
board folders, put each folder's commit there, then run:

```bash
lager id check --working-copy
```

Make your own UIDs with `lager id new`; do not reuse the ones here.
