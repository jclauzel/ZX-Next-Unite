# The licences of what a release holds

The release executables carry other people's software: Python, Qt, PySide6,
pygame-ce, SDL and some twenty Python packages. Their licences ask that the
licence text goes with each copy. These two scripts see to it.

| File | What it does |
|---|---|
| `gather_licences.py` | Writes `THIRD-PARTY-LICENSES.txt`: the licence files of every package installed here that the app needs, Python's own, and the texts below. Run by `release.yml` before PyInstaller, which packs the file into the executable. **Stops the build** when a package has no licence text. |
| `make_texts.py` | Fetches the texts that the packages do not carry into `texts/`. Run by hand, its result is committed. |
| `texts/` | The GNU LGPL 3, GPL 3 and LGPL 2.1, the code of others inside Qt, and the libraries inside pygame-ce. |

```
python extra/licences/gather_licences.py THIRD-PARTY-LICENSES.txt
```

Why `texts/` is needed (looked at on 2027-01-01): the PySide6 6.11.3 wheels
hold only a note about Qt's commercial licence, and the pygame-ce 2.5.9 wheel
holds no licence file at all.

**When Qt or pygame-ce changes version**, run `make_texts.py` with the new ones
(`--qt 6.12 --pygame 2.5.10`; `--only qt` for one part) and read the difference.
**When the app gets a new dependency**, add it to `ROOTS` in
`gather_licences.py`; `tests/test_licences.py` compares that list with
`REQUIREMENTS.txt`.

On Linux PyInstaller also takes libraries of the build machine's own system.
`release.yml` builds twice there: the first build tells which ones
(`--toc build/zx-next-unite/Analysis-00.toc`), and the copyright files of
their Debian packages are added. GNU readline must stay out (GPL v3, for an
interactive prompt the app does not have): `--exclude-module readline`, and the
script stops the build if it finds it.
