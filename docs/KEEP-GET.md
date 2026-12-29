# keep get

Retrieve one or more notes by ID.

## Usage

```bash
keep get ID                           # Current version with similar notes
keep get ID1 ID2 ID3                  # Multiple notes (separated by ---)
keep get ID -V 1                      # Previous version
keep get ID -V -1                     # Oldest archived version
keep get "ID@V{1}"                    # Same as -V 1 (version identifier syntax)
keep get "ID@V{-1}"                   # Same as -V -1
```

## Options

| Option | Description |
|--------|-------------|
| `-V`, `--version N` | Version selector (`N>=0` from current, `N<0` from oldest; `-1` oldest) |
| `-H`, `--history` | List previous versions (default 10, use `-n` to override) |
| `-S`, `--similar` | List similar notes (default 10) |
| `-M`, `--meta` | List meta notes |
| `-P`, `--parts` | List analysis parts (default 10) |
| `-t`, `--tag KEY[=VALUE]` | Require a tag or a value on the requested note |
| `-n`, `--limit N` | Maximum results for each section (default 10) |

## Default output

By default, `get` and `now` display a note with YAML frontmatter.

```yaml
---
id: %a1b2c3d4
tags:
  project: "myapp"
  topic: "auth"
  kind: "learning"
similar:
  - %e5f6a7b8 (0.89) 2026-01-14 Related authentication...
  - %c9d0e1f2 (0.85) 2026-01-13 Token handling notes...
meta/learnings:
  - %d3e4f5a6 Token refresh needs clock sync
prev:
  - @V{1} 2026-01-14 Previous summary text...
---
Document summary here...
```

## Multiple IDs

```bash
keep get doc:1 doc:2 doc:3            # Notes separated by ---
keep --json get doc:1 doc:2           # One JSON array in argument order
keep --ids list -l 5 | xargs keep get # Pipe from list
```

With one ID, JSON output is a single object. With several IDs, the array contains the notes found that match all filters. Missing and unmatched IDs are reported on stderr. The command exits with an error if no notes matched.

## Parts

Access structural parts produced by `keep analyze`:

```bash
keep get "ID@P{1}"                    # Part 1 of a note
keep get "ID@P{3}"                    # Part 3
keep get ID --parts                   # List analysis parts
```

A part reference reads the saved part text and tags, including `_base_id`, `_part_num` and `_total_parts`. You can read a part before its embedding is ready.

## Display modes

```bash
keep get ID --history                 # Current version and previous versions
keep get ID --history -n 20           # Show 20 versions
keep get ID --parts                   # List part numbers and summaries
keep get ID --similar                 # Show similar notes
keep get ID --similar -n 20           # Show 20 similar notes
keep get ID --meta                    # Show meta notes
keep get ID --meta -n 5              # Show 5 meta notes per section
```

Use `--ids` to print one complete reference per line. For example, `keep --ids get ID --parts` prints `ID@P{1}`, `ID@P{2}` and so on. `keep --ids get ID --history` starts with `ID@V{0}` for the current version and lists earlier versions. Empty sections produce no output.

## Tag filtering

```bash
keep get ID -t project                # Any project
keep get ID -t project=myapp          # Require a particular project
keep get ID -t topic=a -t topic=b     # Both values must be present
```

`get` compares each value without regard to case. It checks the requested note before returning JSON, history, parts, metadata, or similar notes.

## See Also

- [VERSIONING.md](VERSIONING.md) — Version identifiers and history
- [KEEP-FIND.md](KEEP-FIND.md) — Search for items by meaning
- [META-TAGS.md](META-TAGS.md) — Contextual queries (`.meta/*`)
- [REFERENCE.md](REFERENCE.md) — Quick reference index
